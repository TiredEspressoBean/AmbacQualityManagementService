"""Optional BOM lines on the floor: how much of one a unit draws (user ruling 2026-11-24).

An optional line (an O-ring kit fitted when the old one is cracked) was never drawn:
nobody recorded whether it went in, so its stock never moved. Two ways to say, per
optional line at its consuming step, in this order:

1. **A "used?" question** (`optionalPartUsed` node) on the step's work instructions —
   the operator answers used / not used and how many, per unit. Required: the unit
   can't leave the step unanswered on any gated path. The draw is made from the answer
   when the unit leaves the step, through the normal consume path (`consume_for_step`).
2. **Else the line's usage %** — drawn automatically at that rate as units pass. A
   running total over the work order keeps the count exact in whole units: after n
   units, round_half_up(n x qty x %) have been drawn, never more than n x qty; each unit
   draws the difference from what's already drawn, so a short shelf catches up later.
   Round half up rather than floor: the drawn count is never more than half a unit
   off the true rate either way, where floor runs a whole unit behind and draws nothing
   at all for small rates. Cycle counts square what's left.
3. **Else** nothing is drawn, as before.

Planning reads the usage % too (`bom.planned_share`); the question only decides draws.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

NODE_TYPE = 'optionalPartUsed'


def _walk(node, out):
    if isinstance(node, dict):
        if node.get('type') == NODE_TYPE:
            attrs = node.get('attrs') or {}
            if attrs.get('node_id') and attrs.get('bom_line_id'):
                out.append(attrs)
        for value in node.values():
            _walk(value, out)
    elif isinstance(node, list):
        for value in node:
            _walk(value, out)


def _node_attrs(doc) -> list:
    out: list = []
    _walk(doc, out)
    return out


def _has_node(node) -> bool:
    if isinstance(node, dict):
        return node.get('type') == NODE_TYPE or any(_has_node(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_node(v) for v in node)
    return False


def questions_for_step(step) -> dict:
    """`{bom_line_id: (substep, node_id)}`: the optional lines the step's work
    instructions ask "used?" about."""
    out: dict = {}
    for substep in step.substeps.filter(archived=False):
        for attrs in _node_attrs(substep.body_blocks):
            out.setdefault(str(attrs['bom_line_id']), (substep, attrs['node_id']))
    return out


def current_line(line_id, cache: dict | None = None):
    """The line in force for a question that names `line_id`: the line itself while its
    BOM is the released one, else the line at the same number, of the same item, on the
    latest released revision — a revision copies its lines with new ids, and an answer
    keyed by the old id was never drawn (inventory hunt 2026-12-08 #6). None when the
    BOM in force has no such optional line any more: nothing to ask about."""
    from Tracker.models import BOMLine
    from Tracker.services.mes.consumption import _released_bom_lines
    line = (BOMLine.objects.filter(pk=line_id)  # tenant-safe: id from the tenant's own node
            .select_related('bom', 'material', 'component_type').first())
    if line is None:
        return None
    in_force = _released_bom_lines(line.bom.part_type_id, {} if cache is None else cache)
    for cur in in_force:
        if cur.id == line.id:
            return cur
    if line.line_number is None:
        return None
    return next((cur for cur in in_force
                 if cur.is_optional and cur.line_number == line.line_number
                 and cur.material_id == line.material_id
                 and cur.component_type_id == line.component_type_id), None)


def questions_in_force(step, cache: dict | None = None) -> dict:
    """`questions_for_step`, keyed by the line IN FORCE each question is about — what
    consumption draws by, and what `unanswered` and `validate_answer` check against."""
    out: dict = {}
    for line_id, question in questions_for_step(step).items():
        cur = current_line(line_id, cache)
        if cur is not None:
            out.setdefault(str(cur.id), question)
    return out


def substep_refusal(body, *, optional=False, scope=None, sampled=False,
                    once_per_lot=False) -> str | None:
    """Why a substep body with a "used?" question can't be saved, or None. The question
    is required of every unit, so it goes only on a substep every unit runs: not an
    optional one, not one a sampling rule selects units for, not a batch or
    once-per-lot one. Any "used?" node counts, its line picked or not: where it sits is
    wrong either way (and a draft's forked step may offer no line to pick)."""
    if not _has_node(body or {}):
        return None
    every_unit = "A \"used?\" question must be answered by every unit, so it can't go on "
    if optional:
        return every_unit + "an optional substep."
    if sampled:
        return every_unit + "a substep with a sampling rule."
    if scope == 'batch':
        return every_unit + "a batch substep."
    if once_per_lot:
        return every_unit + "a substep done once per lot."
    return None


def _execution_at(part, step):
    """The unit's latest visit to `step` — the one its answers belong to."""
    from Tracker.models import StepExecution
    return (StepExecution.objects.filter(part=part, step=step)  # tenant-safe: by the part FK
            .order_by('-entered_at').first())


def _reopened(execution, substep) -> bool:
    """The substep was voided for re-capture and not completed again: what it held
    is the wrong answer it was voided for, not this unit's answer."""
    from Tracker.models import SubstepCompletion
    done = SubstepCompletion.objects.filter(  # tenant-safe: by the execution FK
        step_execution=execution, substep=substep)
    return (done.filter(is_voided=True).exists()
            and not done.filter(is_voided=False).exists())


def answer_for(part, step, node_id, substep):
    """This unit's live answer to a "used?" node on its latest visit, or None — None
    too while its substep is voided for re-capture (operator_capture._build_state)."""
    from Tracker.models import SubstepResponse
    execution = _execution_at(part, step)
    if execution is None or _reopened(execution, substep):
        return None
    sr = (SubstepResponse.objects  # tenant-safe: by the execution FK
          .filter(step_execution=execution, substep=substep, node_id=node_id, archived=False)
          .order_by('-updated_at').first())
    return (sr.value_json or {}) if sr is not None else None


def is_reman(part) -> bool:
    """A reman unit never draws an optional line this way (replace-if-worn runs through
    findings), so its "used?" question doesn't hold it either — consumption's rule."""
    wo = part.work_order
    return bool(wo is not None and wo.cores.exists())


def unanswered(part, step) -> list[str]:
    """The optional parts the step asks about that this unit hasn't answered — a
    release blocker on every path out of the step, whatever gates the step carries
    (services/mes/gates.release_blockers)."""
    from Tracker.models import BOMLine
    # The lines in force: a question about a line the released BOM no longer has asks
    # about nothing consumption would draw.
    questions = questions_in_force(step)
    if not questions or is_reman(part):
        return []
    missing = []
    for line_id, (substep, node_id) in questions.items():
        if answer_for(part, step, node_id, substep) is None:
            line = BOMLine.objects.filter(pk=line_id).select_related(  # tenant-safe: id from the tenant's own BOM
                'material', 'component_type').first()
            missing.append(_line_name(line))
    return missing


def _line_name(line) -> str:
    if line is None:
        return "an optional part"
    item = line.material or line.component_type
    return getattr(item, 'name', None) or "an optional part"


def answer_problem(attrs, cap) -> str | None:
    """Why a submitted answer doesn't satisfy the node, or None (the required check)."""
    if not cap or not isinstance(cap.get('used'), bool):
        return "Say whether it was used"
    if cap['used']:
        from Tracker.services.csv_utils import parse_finite_decimal
        try:
            qty = parse_finite_decimal(cap.get('quantity'), "Quantity")
        except ValueError:
            return "Say how many were used"
        if qty <= 0:
            return "Say how many were used"
    return None


def _named_lots(line, raw_lots) -> list[dict]:
    """The lots an answer names, each checked as one this line can draw: the line's
    item, accepted stock (or partly drawn), not archived, something left. The draw
    takes them in order, each up to what it holds (consumption._draw). Raises
    ValueError naming the lot."""
    import uuid
    from Tracker.models import MaterialLot
    from Tracker.services.mes.bom import buy_line_item
    from Tracker.services.mes.consumption import item_filter
    ids = []
    for row in raw_lots or []:
        lot_id = row.get('lot_id') if isinstance(row, dict) else None
        if not lot_id:
            continue
        try:
            ids.append(str(uuid.UUID(str(lot_id))))
        except ValueError:
            raise ValueError("A named lot isn't a lot.") from None
    if not ids:
        return []
    item = buy_line_item(line)
    lots = {str(l.id): l for l in MaterialLot.objects.filter(pk__in=ids)}  # tenant-safe: .objects auto-scopes
    of_item = set() if item is None else {str(pk) for pk in MaterialLot.objects.filter(  # tenant-safe: .objects auto-scopes
        pk__in=ids, **item_filter(item.key)).values_list('pk', flat=True)}
    out = []
    for lot_id in dict.fromkeys(ids):
        lot = lots.get(lot_id)
        if lot is None:
            raise ValueError("A named lot wasn't found.")
        if lot_id not in of_item:
            raise ValueError(f"Lot {lot.lot_number} isn't {_line_name(line)}.")
        if lot.archived or lot.status not in MaterialLot.ON_HAND_STATUSES:
            raise ValueError(f"Lot {lot.lot_number} is {lot.get_status_display().lower()}; "
                             "only accepted stock can be drawn.")
        if Decimal(str(lot.quantity_remaining or 0)) <= 0:
            raise ValueError(f"Lot {lot.lot_number} has nothing left.")
        out.append({'lot_id': lot_id})
    return out


def validate_answer(substep, node_id, cap, step_execution) -> dict:
    """The answer as stored: the node's line, used or not, how many (0..the line's
    quantity; an omitted quantity is the line's), and any lots named. A unit's answer is
    given once — a different answer for the same visit is refused, as other per-unit
    captures are — until the substep is voided for re-capture. Raises ValueError."""
    from Tracker.models import BOMLine, SubstepCompletion, SubstepResponse
    attrs = next((a for a in _node_attrs(substep.body_blocks) if a['node_id'] == node_id), None)
    if attrs is None:
        raise ValueError("This question isn't on the substep.")
    # Checked against the line in force — the one consumption will draw by.
    line = current_line(attrs['bom_line_id'])
    if line is None or line.archived or not line.is_optional:
        raise ValueError("This question's BOM line is gone or no longer optional.")
    used = cap.get('used')
    if not isinstance(used, bool):
        raise ValueError(f"Say whether {_line_name(line)} was used.")
    quantity = Decimal('0')
    if used:
        raw = cap.get('quantity')
        # A finite number or a ValueError (text or "nan" raised InvalidOperation: a 500).
        from Tracker.services.csv_utils import parse_finite_decimal
        quantity = (Decimal(str(line.quantity)) if raw in (None, '')
                    else parse_finite_decimal(raw, f"{_line_name(line)}: quantity"))
        if quantity <= 0 or quantity > Decimal(str(line.quantity)):
            raise ValueError(f"{_line_name(line)}: used is 1 to {line.quantity}; "
                             f"answer 'Not used' for none.")
    lots = _named_lots(line, cap.get('lots')) if used else []
    answer = {'node_id': node_id, 'kind': cap.get('kind'), 'bom_line_id': str(line.id),
              'used': used, 'quantity': str(quantity), 'lots': lots}
    # Only a live completion holds the answer: after a void the substep is re-captured,
    # and the corrected answer replaces the wrong one (operator_capture._already_recorded).
    live = SubstepCompletion.objects.filter(  # tenant-safe: by the execution FK
        step_execution=step_execution, substep=substep, is_voided=False).exists()
    prior = (SubstepResponse.objects  # tenant-safe: by the execution FK
             .filter(step_execution=step_execution, substep=substep, node_id=node_id,
                     archived=False).first()) if live else None
    if prior is not None and prior.value_json:
        same = (prior.value_json.get('used') == used
                and Decimal(str(prior.value_json.get('quantity') or 0)) == quantity)
        if not same:
            raise ValueError(f"{_line_name(line)} was already answered for this unit at "
                             f"this step.")
    return answer


def note_skipped_draw(part, step, why: str) -> None:
    """Log that a unit left `step` by a move that draws nothing (an MRB routing, a
    disposition's rework rollback) when the step consumes an optional line: as on the
    other skip-gate paths, not drawn rather than stranding the unit. A required line
    isn't drawn on these moves either — the visit's work didn't finish."""
    import logging
    from Tracker.models import BOMLine
    if step is None or part.part_type_id is None:
        return
    names = [_line_name(l) for l in BOMLine.objects.filter(  # tenant-safe: .objects auto-scopes
        bom__part_type_id=part.part_type_id, consumed_at_step=step, is_optional=True,
        archived=False).select_related('material', 'component_type')]
    if names:
        logging.getLogger(__name__).warning(
            "Optional part(s) %s not drawn for part=%s leaving step=%s (%s).",
            ", ".join(names), part.id, step.id, why)


def rate_quantity(part, step, line) -> Decimal:
    """What this unit draws of an optional line at its usage %: the running target
    for the work order after this unit, less what's already been drawn there."""
    from django.db import transaction
    from Tracker.models import WorkOrder
    wo_id = part.work_order_id
    if wo_id is None or line.usage_percent is None:
        return Decimal('0')
    # This unit is one more pass of the line through the step, counted on the work
    # order (a rework re-entry is another pass, as for required lines). Counted from
    # step executions it read 0 for units moved with none — every unit then drew
    # nothing (walk 2026-11-24). Locked, so two units leaving at once count twice.
    with transaction.atomic():
        wo = WorkOrder.objects.select_for_update().get(pk=wo_id)  # tenant-safe: by the part's FK
        passes = dict(wo.optional_usage_passes or {})
        key = f"{line.id}:{step.id}"
        n = int(passes.get(key, 0)) + 1
        passes[key] = n
        wo.optional_usage_passes = passes
        wo.save(update_fields=['optional_usage_passes'])
    per_unit = Decimal(str(line.quantity))
    target = (Decimal(n) * per_unit * Decimal(str(line.usage_percent)) / Decimal(100)
              ).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    target = min(target, Decimal(n) * per_unit)
    # What THIS line has drawn at its rate, kept beside its pass count: a sum of the
    # item's usages at the step also counted a required line of the same item there,
    # and every "used?"-answered draw (review 2026-12-01).
    drawn = Decimal(str(passes.get(f"{key}:drawn", '0')))
    return max(Decimal('0'), target - drawn)


def record_rate_draw(part, step, line, drawn) -> None:
    """Add what a unit drew of an optional line at its rate to the line's running total
    on the work order (rate_quantity reads it)."""
    from Tracker.models import WorkOrder
    if not drawn or part.work_order_id is None:
        return
    wo = WorkOrder.objects.select_for_update().get(pk=part.work_order_id)  # tenant-safe: by the part's FK
    passes = dict(wo.optional_usage_passes or {})
    key = f"{line.id}:{step.id}:drawn"
    passes[key] = str(Decimal(str(passes.get(key, '0'))) + Decimal(str(drawn)))
    wo.optional_usage_passes = passes
    wo.save(update_fields=['optional_usage_passes'])
