"""How the dock is doing — receiving's own numbers, not the suppliers'.

Scorecards measure suppliers. A receiving lead needs the department's view: how much
came in, how long lots sit before a decision, what is held and why, and how much was
rejected. Everything is read from records the dock already writes:

- receipts: MaterialLot.received_date
- time to decision: the lot's receiving inspection run (StepExecution with the lot as
  subject) — opened at entered_at, decided at exited_at
- holds: current QUARANTINE lots by hold_reason, and holds released in the period
  (RecordEdit on hold_reason)
- rejects: dispositions opened on lots in the period, in pieces
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from statistics import median

from Tracker.models.lot_status_meaning import PENDING_DECISION as PENDING_STATUSES  # noqa: E402


def dock_metrics(tenant, days: int = 30, today=None) -> dict:
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Count, Sum
    from Tracker.models import MaterialLot, RecordEdit, StepExecution
    from Tracker.services.core.clock import plant_date, plant_midnight, plant_tz, tenant_today

    today = today or tenant_today(tenant)
    start = today - timedelta(days=days - 1)
    lots = MaterialLot.objects.filter(tenant=tenant, archived=False)  # tenant-safe: explicit tenant filter
    lot_ct = ContentType.objects.get_for_model(MaterialLot)
    # A split lot carries its parent's receipt date but isn't a second delivery; an
    # opening balance the Stock on Hand sheet loaded never came across the dock
    # (received_here, ruling 12/28) — counted, it padded receipts and diluted PPM.
    deliveries = lots.filter(parent_lot__isnull=True).received_here()

    # Receipts per day, every day in the window (zero days included, so a gap reads as one).
    per_day = {r["received_date"]: r for r in (
        deliveries.filter(received_date__gte=start, received_date__lte=today)
        .values("received_date").annotate(n=Count("id")))}
    receipts = [{"date": start + timedelta(days=i),
                 "lots": per_day.get(start + timedelta(days=i), {}).get("n", 0)}
                for i in range(days)]

    # Waiting now, and how long the oldest has waited — per DELIVERY: a pending lot split
    # into pieces (a partial move) is one receipt waiting, not one per piece (audit F,
    # 2026-11-19). Keyed by the delivery a piece came from, so a piece still waiting
    # counts even once its parent has been decided.
    # Which lots are waiting is the inspection queue's own rule (awaiting_inspection:
    # held-at-receiving lots too, a customer's bulk cores not): the tile read 4 beside
    # the queue's 6 (walk 2026-12-02, U8).
    from Tracker.services.mes.inventory import delivery_roots
    from Tracker.services.qms.incoming_inspection import awaiting_inspection
    waiting_rows = dict(awaiting_inspection(lots).exclude(received_date__isnull=True)
                        .values_list("id", "received_date"))
    # The delivery at the top of each piece's split tree, at any depth (delivery_roots).
    waiting_by_delivery = {}
    for lot_id, root in delivery_roots(waiting_rows).items():
        waiting_by_delivery.setdefault(root, waiting_rows[lot_id])
    waiting = list(waiting_by_delivery.values())
    oldest_wait_days = max(((today - d).days for d in waiting), default=None)

    # Time from inspection opened to decision, for runs decided in the window.
    runs = list(StepExecution.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, subject_content_type=lot_ct, exited_at__isnull=False, archived=False,
        # The plant's days, as instants: `__date` reads the active zone (UTC outside a
        # request or tenant_context).
        exited_at__gte=plant_midnight(start, tenant),
        exited_at__lt=plant_midnight(today + timedelta(days=1), tenant))
        .values_list("entered_at", "exited_at", "subject_id"))
    received_on = dict(lots.filter(id__in=[s for _, _, s in runs])
                       .values_list("id", "received_date"))
    # A deleted lot's inspection isn't a decision the dock made (the archived-link rule).
    runs = [r for r in runs if r[2] in received_on]
    inspect_hours = [(out - inn).total_seconds() / 3600 for inn, out, _ in runs if inn and out]
    # The plant's day it left the dock, against the plant's day it arrived: UTC's day of
    # an evening decision in New York counted a day too many (batch 61, 4).
    tz = plant_tz(tenant)
    dock_days = [(plant_date(out, tz=tz) - received_on[s]).days for _, out, s in runs
                 if out and received_on.get(s) is not None]

    # Holds: what's held now, by reason; and how many were released in the window.
    # Every hold counts: a lot held for its CoC and its heat number is in both bars.
    from collections import Counter
    from Tracker.services.qms.lot_holds import holds
    # Per delivery: a piece following its held parent is the parent's hold, not another
    # (MaterialLotQuerySet.deliveries) — Needs you counted 1 where this counted 3.
    held_counts = Counter(code for lot in lots.filter(status="QUARANTINE").exclude(hold_reason="")
                          .deliveries()
                          for code in holds(lot))
    # The plant's days, as instants (`__date` reads UTC outside a request).
    since, until = plant_midnight(start, tenant), plant_midnight(today + timedelta(days=1), tenant)
    # old_value="" is a hold being placed, not released (supply round 1, S13). A release
    # writes one row per hold code, so releasing a lot's second hold counts too.
    released = (RecordEdit.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, content_type=lot_ct, field_name="hold_reason",
        edited_at__gte=since, edited_at__lt=until)
        .exclude(old_value="")
        .values("old_value").annotate(n=Count("id")).order_by("-n"))

    # Rejected in the window: confirmed rejects of supply (supplier_scorecard.supply_rejects
    # — not an unconfirmed whole-lot request, not accepted stock damaged in house).
    from Tracker.services.qms.supplier_scorecard import supply_rejects
    rejected = supply_rejects().filter(
        tenant=tenant, material_lot__isnull=False, created_at__gte=since, created_at__lt=until)
    # PPM counts pieces: lots kept in each (EA) only — 40 kg of bar stock is no number of
    # pieces — and our own stock only, as received is (customer property isn't ours to
    # count either side). Summing every unit and every owner on top, mixed kilograms
    # into pieces and divided customer rejects by a total that excluded them.
    # Lots rejected counts deliveries: a partial reject decided in two dispositions, or on
    # a piece split off at any depth, is one lot rejected (inventory.delivery_roots).
    from Tracker.services.mes.inventory import delivery_roots
    roots = delivery_roots(set(rejected.values_list("material_lot_id", flat=True)))
    # Received here only, as the deliveries are (received_here — one rule): a reject of
    # an opening balance, or of a piece split from one, isn't a dock reject.
    here = set(lots.filter(id__in=set(roots.values())).received_here().values_list("id", flat=True))
    lot_ids = {lot for lot, root in roots.items() if root in here}
    rejected = rejected.filter(material_lot_id__in=lot_ids)
    rejects = {"n": len({roots[lot] for lot in lot_ids})}
    # Rejects reach the lot through a link, so they name its owner; the deliveries are
    # lots, read through MaterialLot.our_stock.
    pieces = (rejected.filter(material_lot__unit_of_measure__iexact="EA",
                              material_lot__owner__isnull=True)
              .aggregate(q=Sum("quantity"))["q"]) or Decimal("0")
    received_pieces = (deliveries.filter(received_date__gte=start, received_date__lte=today,
                                         unit_of_measure__iexact="EA").our_stock()
                       .aggregate(q=Sum("quantity"))["q"]) or Decimal("0")

    def _med(values):
        return round(median(values), 1) if values else None

    return {
        "days": days,
        "receipts": receipts,
        "lots_received": sum(r["lots"] for r in receipts),
        "awaiting_decision": len(waiting),
        "oldest_wait_days": oldest_wait_days,
        "decided": len(runs),
        "median_inspection_hours": _med(inspect_hours),
        "median_days_to_decision": _med(dock_days),
        "held_now": [{"reason": code, "lots": n} for code, n in held_counts.most_common()],
        "holds_released": [{"reason": r["old_value"], "lots": r["n"]} for r in released],
        "lots_rejected": rejects["n"] or 0,
        "pieces_rejected": float(pieces),
        # Pieces rejected per million received: the defect rate behind the reject rate.
        "ppm_rejected": (round(float(pieces) / float(received_pieces) * 1_000_000)
                         if received_pieces else None),
    }
