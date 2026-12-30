"""Shipping to the customer — the outbound half of the dock.

A part leaves on a **shipment**: one physical consignment to one customer, on one day,
under one paperwork number. Before this, shipping was only the last step of a route —
each part flipped to SHIPPED on its own, so nothing said which parts left together, on
what date, or under which packing slip, and an order line could not say how much of it
had gone.

The route's **Ship step is the queue.** A part reaching a terminal step whose
`terminal_status` is SHIPPED waits there; shipping it completes that step through
`advance_part_step`, so the step's gate (its sign-off substeps — the release check of
ISO 9001 §8.6) runs exactly as it would for one part, and the part ends SHIPPED by the
ordinary path. Finished stock (IN_STOCK, AWAITING_PICKUP) ships too, for routes that end
in the stockroom. Completing one part's Ship step by hand still works; it just leaves
no shipment behind.

A **reman unit** ships here too, once it is finished: a customer's own unit, rebuilt or
declined, goes back to them; exchange stock goes out like any stock. Its route is not
what moves it — the reman stage is (`services.reman.release.dispatch_core`).

Pricing, invoicing and the bill of lading's commercial side belong to the ERP. A
shipment carries the ERP's paperwork number (`reference`) so the two can be matched.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from Tracker.models import part_status_meaning as status_meaning
from Tracker.models import lot_status_meaning

SHIP_TERMINAL = "SHIPPED"
FROM_STOCK = status_meaning.IN_STOCK_STATUSES
# Waiting on a decision someone else owns — never offered for shipping.
NOT_SHIPPABLE = status_meaning.NOT_SHIPPABLE


def is_ship_step(step) -> bool:
    return bool(step and step.is_terminal and (step.terminal_status or "").upper() == SHIP_TERMINAL)


def _order_of(part):
    wo = part.work_order
    return part.order or (wo.related_order if wo is not None else None)


def _customer_of(part):
    """Who ``part`` belongs to. A customer's own reman unit is theirs whatever order it
    sits on; anything else is the customer of its order."""
    from Tracker.services.reman.core_steps import core_of
    core = core_of(part)
    if core is not None and core.returns_to_customer and core.customer_id:
        return core.customer
    order = _order_of(part)
    if order is not None and order.company_id:
        return order.company
    # A customer's returned unit on no order is theirs: it goes back to whoever sent it.
    # One later put on an order (from stock) is that order's customer's, above.
    customer_return = getattr(part, 'customer_return', None) if part.returned_from_id else None
    if customer_return is not None:
        return customer_return.customer
    return None


def ships_as_stock(part) -> bool:
    """Finished and waiting to go: in stock / awaiting pickup, or a customer's returned
    unit whose route ended COMPLETED — a returns process need not end at a Ship step
    (user ruling 2026-11-30, any approved process may be picked), and the unit would
    otherwise have no way out."""
    return (part.part_status in FROM_STOCK
            or (part.part_status == "COMPLETED" and getattr(part, "returned_from_id", None) is not None))


def shippable(part) -> str | None:
    """Why ``part`` can't ship now, or None when it can."""
    from Tracker.services.mes.parts import TERMINAL_PART_STATUSES
    if part.archived:
        return "archived"
    if part.part_status in NOT_SHIPPABLE:
        return f"on hold ({part.get_part_status_display()})"
    from Tracker.services.reman.core_steps import core_of
    from Tracker.services.reman.release import core_shippable
    if (core := core_of(part)) is not None:
        # A reman unit's readiness is its stage, not its route.
        return core_shippable(core)
    if ships_as_stock(part):
        # A returned unit finished on its route with a decision still open (rework left
        # open for its containment, say) waits for it: the decision moves it.
        if part.part_status == "COMPLETED":
            from Tracker.services.mes.parts import status_set_refusal
            return status_set_refusal(part, "SHIPPED")
        return None
    if part.part_status in TERMINAL_PART_STATUSES:
        return f"already {part.get_part_status_display().lower()}"
    if not is_ship_step(part.step):
        return "not at a Ship step yet"
    return None


def _ready_parts(tenant):
    from django.db.models import Exists, OuterRef, Q
    from Tracker.models import Parts, QuarantineDisposition, Steps
    from Tracker.services.reman.release import shippable_core_q
    open_decision = (QuarantineDisposition.unscoped.open()  # tenant-safe: correlated to a tenant-filtered part
                     .filter(part=OuterRef("pk")))
    ship_steps = list(Steps.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, is_terminal=True, terminal_status__iexact=SHIP_TERMINAL)
        .values_list("id", flat=True))
    on_order = Q(order__isnull=False) | Q(work_order__related_order__isnull=False)
    return (Parts.objects.filter(tenant=tenant, archived=False)  # tenant-safe: explicit tenant filter
            .exclude(part_status__in=NOT_SHIPPABLE)
            # Stock is offered only when it is someone's — on an order. Unclaimed stock
            # (harvested components, build-to-stock) still ships when named, but it
            # isn't a queue anyone is waiting on.
            .filter((Q(core_role__isnull=True)
                     # A customer's returned unit in stock — or finished (COMPLETED) on a
                     # returns route — is theirs, order or not.
                     & ((Q(part_status__in=FROM_STOCK) & (on_order | Q(returned_from__isnull=False)))
                        | (Q(part_status="COMPLETED", returned_from__isnull=False)
                           & ~Exists(open_decision))
                        | (Q(step_id__in=ship_steps)
                           & ~Q(part_status__in=status_meaning.ENDED))))
                    # A reman unit the ship refusal lets go (release.shippable_core_q, the
                    # same rule): a customer's own, finished, always someone's; exchange
                    # stock on the same terms as any other stock — on an order.
                    | (shippable_core_q()
                       & (~Q(core_role__status="REBUILT_TO_STOCK") | on_order)))
            .select_related("part_type", "step", "order__company", "core_role__customer",
                            "work_order__related_order__company", "work_order__order_line",
                            "customer_return__customer"))


def ready_to_ship(tenant) -> list[dict]:
    """Parts that can go now, grouped by order — the shipping clerk's board.

    A group is one order (one customer); parts with no order are grouped together with
    no customer, and the clerk names who they go to when shipping. A customer's own
    reman unit not on an order of theirs is grouped under them, with their material."""
    groups: dict = {}
    from Tracker.services.reman.core_steps import core_of
    for p in _ready_parts(tenant):
        order = _order_of(p)
        core = core_of(p)
        company = _customer_of(p)
        # A customer's unit on no order of theirs groups under them, with their lots.
        if order is not None and company is not None and order.company_id != company.id:
            order = None
        # A customer's own unit on no order — a reman unit, a return — groups under them,
        # not into the no-customer group (which it would otherwise stamp with its owner).
        theirs = core is not None or p.returned_from_id is not None
        key = (str(order.id) if order is not None
               else f"owner:{company.id}" if theirs and company is not None else "")
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "order_id": str(order.id) if order is not None else None,
                "order_number": (order.order_number or order.name) if order is not None else None,
                "customer_id": str(company.id) if company is not None else None,
                "customer_name": company.name if company is not None else None,
                "requires_coc": bool(getattr(company, "requires_coc_on_shipment", False)),
                "parts": [],
                "lots": [],
            }
        wo = p.work_order
        line = wo.order_line if wo is not None and wo.order_line_id else None
        g["parts"].append({
            "id": str(p.id),
            "erp_id": p.ERP_id,
            "part_type": p.part_type.name if p.part_type_id else None,
            "work_order": wo.ERP_id if wo is not None else None,
            "order_line": line.line_number if line is not None else None,
            "due_date": line.due_date if line is not None else None,
            "source": ("REMAN" if core is not None
                       else "STOCK" if ships_as_stock(p) else "SHIP_STEP"),
            "status": core.get_status_display() if core is not None else p.get_part_status_display(),
        })
    # A customer's own material, still here: it can go back to them, grouped under them.
    from Tracker.models import MaterialLot
    for lot in (MaterialLot.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=tenant, archived=False, owner__isnull=False, holds_cores=False,
            status__in=SHIPPABLE_LOT_STATUSES, quantity_remaining__gt=0)
            .select_related("owner", "material", "material_type", "location").order_by("lot_number")):
        key = f"owner:{lot.owner_id}"
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "order_id": None, "order_number": None,
                "customer_id": str(lot.owner_id), "customer_name": lot.owner.name,
                "requires_coc": bool(lot.owner.requires_coc_on_shipment), "parts": [], "lots": [],
            }
        g["lots"].append({
            "id": str(lot.id), "lot_number": lot.lot_number, "item_name": lot.item_name or "",
            "quantity_remaining": float(lot.quantity_remaining), "unit_of_measure": lot.unit_of_measure,
            "storage_location": lot.storage_location,
        })
    return sorted(groups.values(), key=lambda g: (g["order_number"] is None, g["order_number"] or "",
                                                  g["customer_name"] or ""))


# Stock on hand (MaterialLot.on_hand) is what can leave.
from Tracker.models.mes_standard import LOT_ON_HAND_STATUSES as SHIPPABLE_LOT_STATUSES  # noqa: E402


def ship(*, tenant, user, parts=(), lots=(), customer=None, carrier: str = "",
         tracking_number: str = "", reference: str = "", notes: str = "",
         expected_delivery: date | None = None, order=None):
    """Ship to one customer on one shipment: serialised ``parts`` and material ``lots``
    (``[{"lot": MaterialLot, "quantity": Decimal | None}]``). All or nothing.

    ``customer`` defaults to the parts' order's company, or a lot's owner; two customers
    can't share a shipment, and a customer's own lot ships only back to them. Each part at
    a Ship step completes it through ``advance_part_step`` (its gate runs); finished stock
    goes straight to SHIPPED. A lot ships whole, or — with a quantity less than what's
    left — that much is split off and the split ships.

    ``order``: the order this fulfils. Stock on no order (an exchange unit rebuilt to
    stock) goes on to it, so delivery and the order book credit the order it actually
    fulfils; its company is the customer. A part already on another order can't.
    """
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import CustomerShipment, MaterialLot, Parts, PartsStatus, RecordEdit
    from Tracker.services.mes import inventory
    from Tracker.services.mes.material_lot import split_material_lot
    from Tracker.services.mes.parts import advance_part_step
    from Tracker.services.reman.core_steps import core_of
    from Tracker.services.reman.release import dispatch_core

    ids = [p.id for p in parts]
    lot_reqs = list(lots)
    if not ids and not lot_reqs:
        raise ValueError("Choose what's going.")

    with transaction.atomic():
        locked = list(Parts.objects.select_for_update(of=("self",))  # tenant-safe: explicit tenant filter
                      .filter(tenant=tenant, id__in=ids)
                      .select_related("step", "part_type", "order__company",
                                      "work_order__related_order__company",
                                      "customer_return__customer"))
        if len(locked) != len(set(ids)):
            raise ValueError("Some of those parts weren't found.")
        problems = [f"{p.ERP_id}: {why}" for p in locked if (why := shippable(p))]
        if order is not None:
            for p in locked:
                # Its order: its own, else its job's — a unit on another order's job is
                # that order's even before Parts.order is set. Stock is no order's
                # (a core rebuilt to stock left the order it came in on).
                its = p.order if p.order_id else (
                    p.work_order.related_order if p.work_order_id and not ships_as_stock(p) else None)
                if its is not None and its.id != order.id:
                    problems.append(f"{p.ERP_id}: on order {its.order_number or its.name}")
            if customer is None:
                customer = order.company
            elif order.company_id != customer.id:
                problems.append(f"order {order.order_number or order.name} is another customer's")
        locked_lots = []
        for req in lot_reqs:
            lot = (MaterialLot.objects.select_for_update(of=("self",))  # tenant-safe: explicit tenant filter
                   .select_related("owner").get(tenant=tenant, pk=req["lot"].pk))
            qty = req.get("quantity")
            qty = lot.quantity_remaining if qty in (None, "") else Decimal(str(qty))
            if lot.status not in SHIPPABLE_LOT_STATUSES or lot.holds_cores:
                problems.append(f"lot {lot.lot_number}: {lot.get_status_display().lower()}, not stock that can ship")
            elif qty <= 0 or qty > lot.quantity_remaining:
                problems.append(f"lot {lot.lot_number}: {lot.quantity_remaining} {lot.unit_of_measure} left, "
                                f"can't ship {qty}")
            locked_lots.append((lot, qty))
        if problems:
            raise ValueError("Can't ship " + "; ".join(problems))

        if customer is not None and not customer.is_customer:
            raise ValueError(f"{customer.name} isn't set up as a customer.")
        owners = {c.id: c for p in locked if (c := _customer_of(p)) is not None}
        owners.update({lot.owner_id: lot.owner for lot, _ in locked_lots if lot.owner_id})
        if customer is None:
            if len(owners) > 1:
                raise ValueError("These are for different customers — ship them separately.")
            customer = next(iter(owners.values()), None)
        elif owners and set(owners) != {customer.id}:
            raise ValueError(f"Some of this belongs to another customer, not {customer.name}.")
        if customer is None:
            raise ValueError("Nothing here is on a customer's order — say who it's going to.")
        if not customer.is_customer:
            raise ValueError(f"{customer.name} isn't set up as a customer.")

        part_ct = ContentType.objects.get_for_model(Parts)
        shipment = CustomerShipment.objects.create(
            tenant=tenant, customer=customer, shipped_by=user if getattr(user, "is_authenticated", False) else None,
            carrier=carrier.strip(), tracking_number=tracking_number.strip(),
            reference=reference.strip(), notes=notes, expected_delivery=expected_delivery)

        for p in locked:
            if order is not None and p.order_id is None:
                # Stock going against the order it fulfils (recorded, so a void takes it
                # off again).
                RecordEdit.objects.create(
                    tenant=tenant, content_type=part_ct, object_id=p.id, field_name="order",
                    old_value="", new_value=str(order.id),
                    reason=f"Shipped on {shipment.shipment_number}", edited_by=user)
                p.order = order
                p.save(update_fields=["order"])
            if (core := core_of(p)) is not None:
                # The reman stage moves the unit, and derives its part status.
                p.customer_shipment = shipment
                p.save(update_fields=["customer_shipment"])
                dispatch_core(core, shipment, user)
                continue
            if ships_as_stock(p):
                # What it was before it went, so a void puts it back exactly (a returned
                # unit finished COMPLETED isn't stock).
                RecordEdit.objects.create(
                    tenant=tenant, content_type=part_ct, object_id=p.id, field_name="part_status",
                    old_value=p.part_status, new_value=PartsStatus.SHIPPED,
                    reason=f"Shipped on {shipment.shipment_number}", edited_by=user)
                old_status = p.part_status
                p.part_status = PartsStatus.SHIPPED
                p.customer_shipment = shipment
                p.save(update_fields=["part_status", "customer_shipment"])
                from Tracker.services.mes.part_status import after_status_change
                after_status_change(p, old_status, PartsStatus.SHIPPED, user)
                continue
            p.customer_shipment = shipment
            p.save(update_fields=["customer_shipment"])
            try:
                advance_part_step(p, operator=user)
            except ValueError as e:
                raise ValueError(f"{p.ERP_id}: {e}") from e
            p.refresh_from_db(fields=["part_status"])
            if p.part_status != PartsStatus.SHIPPED:
                raise ValueError(f"{p.ERP_id} didn't finish as shipped ({p.get_part_status_display()}).")

        lot_ct = ContentType.objects.get_for_model(MaterialLot)
        for lot, qty in locked_lots:
            if qty < lot.quantity_remaining:
                lot = split_material_lot(lot, qty, reason=f"Shipped on {shipment.shipment_number}")
            # What went is recorded, so a void can put it back.
            RecordEdit.objects.create(
                tenant=tenant, content_type=lot_ct, object_id=lot.id, field_name="quantity_remaining",
                old_value=str(lot.quantity_remaining), new_value="0",
                reason=f"Shipped on {shipment.shipment_number}", edited_by=user)
            inventory.mark_lot_shipped(lot)
            lot.refresh_from_db()
            lot.quantity_remaining = Decimal("0")
            lot.customer_shipment = shipment
            lot.save(update_fields=["quantity_remaining", "customer_shipment", "updated_at"])

        orders = {o.id: o for p in locked if (o := _order_of(p)) is not None}
        # A delivery is a change to what each order is still owed: stock shipped against an
        # order ends no job of it, so nothing else asked the order to complete.
        from Tracker.services.mes.work_order import recheck_order
        for o in orders.values():
            o.refresh_from_db(fields=["order_status"])
            recheck_order(o)
        transaction.on_commit(lambda: _announce(shipment, list(orders.values())))
    return shipment


def ship_parts(*, tenant, parts, user, **kwargs):
    """Serialised parts only — see ``ship``."""
    return ship(tenant=tenant, user=user, parts=parts, **kwargs)


def _announce(shipment, orders) -> None:
    """One `order.shipped` per order on the shipment. Off by default per tenant (the
    event's default_on); a rule turns it on and routes it to the customer's contacts."""
    from Tracker.services.core.notifications import emit
    from Tracker.services.mes.events import OrderShippedPayload
    for order in orders:
        emit("order.shipped", shipment.tenant, OrderShippedPayload(
            id=str(order.id), tenant_id=str(shipment.tenant_id),
            order_number=order.order_number or order.name,
            customer_id=str(shipment.customer_id), customer_name=shipment.customer.name,
            shipped_at=shipment.shipped_at, carrier=shipment.carrier,
            tracking_number=shipment.tracking_number,
            expected_delivery=shipment.expected_delivery.isoformat() if shipment.expected_delivery else None),
            idempotency_key=f"order.shipped:{shipment.id}:{order.id}")


def void_shipment(shipment, *, user, reason: str) -> None:
    """A shipment recorded by mistake — the parts didn't go. They come back to where
    they waited: a part from a Ship step is back at that step with a fresh visit (its
    sign-off runs again when it really ships); a part from stock is back in stock. A
    work order or order closed by the shipment reopens.

    Not for goods that went and came back — that is a return (RMA), a new receipt."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import (
        MaterialLot, OrdersStatus, Parts, PartsStatus, RecordEdit, StepExecution, WorkOrderStatus,
    )
    from Tracker.services.mes import inventory
    from Tracker.services.reman.core_steps import core_of
    from Tracker.services.reman.release import undispatch_core
    part_ct = ContentType.objects.get_for_model(Parts)

    if shipment.is_voided:
        raise ValueError("This shipment is already voided.")
    if not (reason or "").strip():
        raise ValueError("Say why the shipment is being voided.")
    # A unit on it came back as a customer return: it did go, and the return is new work
    # on that unit — the shipment it left on stands (customer returns, 2026-11-30).
    came_back = (Parts.objects  # tenant-safe: keyed to a scoped shipment
                 .filter(returned_from__customer_shipment=shipment)
                 .select_related("customer_return", "returned_from")
                 .order_by("created_at", "pk").first())   # any one refuses; the same one each time
    if came_back is not None:
        raise ValueError(f"{came_back.returned_from.ERP_id} came back as a return "
                         f"({came_back.customer_return.return_number}); the shipment it left on stands.")
    from Tracker.services.qms import customer_return as returns
    with transaction.atomic():
        touched = {}   # the orders this shipment delivered to: each is owed again
        for p in shipment.parts.select_for_update(of=("self",)).select_related(  # tenant-safe: reverse FK from a scoped shipment
                "step", "work_order__related_order"):
            if (o := _order_of(p)) is not None:
                touched[o.id] = o
            # Stock it put on an order (ship's record) is stock again, on no order.
            if RecordEdit.objects.filter(  # tenant-safe: explicit tenant filter
                    tenant=p.tenant, content_type=part_ct, object_id=p.id, field_name="order",
                    old_value="", new_value=str(p.order_id),
                    reason=f"Shipped on {shipment.shipment_number}").exists():
                p.order = None
                p.save(update_fields=["order"])
            if (core := core_of(p)) is not None:
                # Back to the stage it left from. Its work order closed when the work
                # ended, not when it shipped, so nothing reopens.
                RecordEdit.objects.create(
                    tenant=p.tenant, content_type=part_ct, object_id=p.id, field_name="customer_shipment",
                    old_value=str(shipment.id), new_value="", reason=reason.strip(), edited_by=user)
                p.customer_shipment = None
                p.save(update_fields=["customer_shipment"])
                undispatch_core(core)
                continue
            if p.part_status == PartsStatus.RMA_CLOSED and p.returned_from_id:
                # A return sent back unrepaired that didn't go: held again as it was, its
                # decision and its return reopened — not put into stock.
                p.part_status = returns.undo_return_unrepaired(p, user=user, reason=reason.strip())
            elif is_ship_step(p.step):
                p.part_status = PartsStatus.IN_PROGRESS   # back to work: put_back_to_work below
            else:
                # Back to what it was before it went (the record ship wrote), else stock.
                before = (RecordEdit.objects  # tenant-safe: explicit tenant filter
                          .filter(tenant=p.tenant, content_type=part_ct, object_id=p.id,
                                  field_name="part_status", new_value=PartsStatus.SHIPPED,
                                  reason=f"Shipped on {shipment.shipment_number}")
                          .order_by("-edited_at").first())
                prior = before.old_value if before is not None else ""
                p.part_status = prior if prior in status_meaning.FINISHED_HERE else PartsStatus.IN_STOCK
            # The shipment keeps its list of what was on it, through this record.
            RecordEdit.objects.create(
                tenant=p.tenant, content_type=part_ct, object_id=p.id, field_name="customer_shipment",
                old_value=str(shipment.id), new_value="", reason=reason.strip(), edited_by=user)
            p.customer_shipment = None
            p.save(update_fields=["part_status", "customer_shipment"])
            returns.follow(p)   # a returned unit: its return follows it back
            if p.part_status == PartsStatus.IN_PROGRESS:
                # Back to work at its ship step: the order its shipping closed reopens
                # (short-closed too) and a visit opens (parts.put_back_to_work). A unit
                # back in stock or awaiting pickup was finished before it went — its
                # order wasn't closed by the shipment and stays as it is (pattern search
                # 12/17, 8: it reopened orders the shipment never closed).
                from Tracker.services.mes.parts import put_back_to_work
                put_back_to_work(p, user, f"Shipment {shipment.shipment_number} voided: {reason.strip()}")
        lot_ct = ContentType.objects.get_for_model(MaterialLot)
        for lot in shipment.material_lots.select_for_update(of=("self",)):  # tenant-safe: reverse FK from a scoped shipment
            shipped = (RecordEdit.objects.filter(  # tenant-safe: explicit tenant filter
                tenant=lot.tenant, content_type=lot_ct, object_id=lot.id, field_name="quantity_remaining",
                reason=f"Shipped on {shipment.shipment_number}").order_by("-edited_at").first())
            RecordEdit.objects.create(
                tenant=lot.tenant, content_type=lot_ct, object_id=lot.id, field_name="customer_shipment",
                old_value=str(shipment.id), new_value="", reason=reason.strip(), edited_by=user)
            inventory.unship_lot(lot)
            lot.refresh_from_db()
            lot.quantity_remaining = Decimal(shipped.old_value) if shipped else lot.quantity
            lot.customer_shipment = None
            lot.save(update_fields=["quantity_remaining", "customer_shipment", "updated_at"])
            _rejoin_split(lot, shipment, user, reason.strip(), lot_ct)
        shipment.void(user, reason.strip())
        # What it delivered is owed again (ship()'s recheck, reversed): stock shipped
        # against an order completed it without ending any of its jobs.
        from Tracker.services.mes.work_order import recheck_order
        for o in touched.values():
            o.refresh_from_db(fields=["order_status"])
            recheck_order(o)


def _rejoin_split(lot, shipment, user, reason: str, lot_ct) -> None:
    """A piece split off to ship on ``shipment`` rejoins its parent when the shipment is
    voided: one lot number again, as if it hadn't shipped (user decision 2026-10-26,
    Corrections #33). The piece is retired — kept, pointing at its parent, with nothing
    left — rather than deleted. A split made for this shipment is a child created after
    the shipment was (ship() records the shipment first); a lot that was already a child
    before it shipped stays as it was."""
    from Tracker.models import MaterialLot, RecordEdit
    if not lot.parent_lot_id or lot.created_at < shipment.created_at:
        return
    parent = MaterialLot.objects.select_for_update().get(pk=lot.parent_lot_id)  # tenant-safe: FK from a scoped lot
    if parent.archived or parent.status not in lot_status_meaning.STOCK_OR_USED_UP:
        return  # the parent has since been rejected, scrapped or shipped: the piece stays its own lot
    qty = lot.quantity_remaining
    RecordEdit.objects.create(
        tenant=parent.tenant, content_type=lot_ct, object_id=parent.id, field_name="quantity_remaining",
        old_value=str(parent.quantity_remaining), new_value=str(parent.quantity_remaining + qty),
        reason=f"{lot.lot_number} rejoined: {shipment.shipment_number} voided — {reason}", edited_by=user)
    parent.quantity_remaining += qty
    if parent.status == "CONSUMED":
        parent.status = "ACCEPTED"  # emptied by the split; stock again
    parent.save(update_fields=["quantity_remaining", "status", "updated_at"])
    RecordEdit.objects.create(
        tenant=lot.tenant, content_type=lot_ct, object_id=lot.id, field_name="quantity_remaining",
        old_value=str(qty), new_value="0",
        reason=f"Rejoined {parent.lot_number}: {shipment.shipment_number} voided — {reason}", edited_by=user)
    lot.quantity_remaining = Decimal("0")
    lot.status = "CONSUMED"
    lot.save(update_fields=["quantity_remaining", "status", "updated_at"])


def order_shipping(order) -> dict:
    """What each line of ``order`` asked for, what has gone, and whether it went on
    time. Shipped counts every SHIPPED part on the line's work orders; dates come from
    shipments, so a part shipped by hand at its Ship step counts but has no date."""
    from collections import defaultdict
    from Tracker.models import Parts
    from Tracker.services.core.clock import plant_tz
    tz = plant_tz(order.tenant)
    lines = list(order.lines.filter(archived=False).order_by("line_number"))  # tenant-safe: reverse FK from a scoped order
    from django.db.models import Q
    by_line = defaultdict(list)
    # Its line-pegged work orders' units — not one now on another order (that order's) …
    for p in (Parts.objects.filter(  # tenant-safe: FK to a scoped order
            Q(order__isnull=True) | Q(order=order),
            work_order__order_line__order=order, part_status="SHIPPED", archived=False)
            .select_related("customer_shipment", "work_order")):
        by_line[p.work_order.order_line_id].append(p)
    # … and its linked units (a repair core shipped from its teardown order, exchange
    # stock shipped against it), dealt to its lines as the order book and on-time
    # delivery deal them (order_book.linked_unit_dues — one home). Counted only by the
    # WO path, a reman order with every core shipped read "Not shipped".
    from Tracker.services.mes.order_book import linked_unit_dues
    dealt = linked_unit_dues([order.id])
    seen = {p.id for ps in by_line.values() for p in ps}
    # Delivered: shipped, or destroyed at the customer's instruction — which fulfils its line
    # though nothing ships (Parts.destroyed_for_customer_q).
    for p in (Parts.objects.filter(  # tenant-safe: ids from the scoped order's own deal
            Q(part_status="SHIPPED") | Parts.destroyed_for_customer_q(),
            id__in=[pid for pid in dealt if pid not in seen], archived=False)
            .select_related("customer_shipment")):
        line = dealt[p.id][0]
        if line is not None:
            by_line[line.id].append(p)

    out = []
    for line in lines:
        shipped = by_line.get(line.id, [])
        dates: dict = defaultdict(int)
        numbers: dict = {}
        for p in shipped:
            s = p.customer_shipment
            if s is not None and not s.is_voided:
                dates[s.id] += 1
                numbers[s.id] = (s.shipment_number, s.shipped_at)
        shipments = [{"shipment_id": str(sid), "shipment_number": numbers[sid][0],
                      "shipped_at": numbers[sid][1], "quantity": n,
                      # The plant's day it shipped, not UTC's (supply round 1, S8).
                      "on_time": (line.due_date is None
                                  or numbers[sid][1].astimezone(tz).date() <= line.due_date)}
                     for sid, n in sorted(dates.items(), key=lambda kv: numbers[kv[0]][1])]
        qty = len(shipped)
        out.append({
            "line_id": str(line.id), "line_number": line.line_number,
            "part_type": line.part_type.name, "ordered": line.quantity, "shipped": qty,
            "due_date": line.due_date,
            "state": "SHIPPED" if qty >= line.quantity else ("PART_SHIPPED" if qty else "OPEN"),
            "shipments": shipments,
        })
    return {"order_id": str(order.id), "lines": out}


def delivery_performance(tenant, days: int = 90, *, units=None) -> dict:
    """On-time delivery to customers: of the shipments made in the window against a
    due date, how many went on or before it.

    The due date is the work order's **order line** where there is one, and the work
    order's own ``expected_completion`` where there isn't — a shop that raises work
    orders directly, without order lines, is otherwise invisible to this measure.

    A work order with neither date cannot be judged, so it is excluded — but counted
    and returned as ``unmeasured``. Dropping it silently is what made this figure
    untrustworthy: it reported a confident percentage of a subset while the rest of
    the shipping went unmentioned. A number that says "100% of 2, with 4 I could not
    measure" is honest; one that just says 100% is not.

    `units`: the Parts queryset to measure (a viewer's `for_user`, so a figure beside
    scoped rows is scoped too); every unit in the tenant when None.
    """
    from Tracker.models import Parts
    from Tracker.services.core.clock import last_plant_days, plant_tz
    from Tracker.services.mes.order_book import linked_unit_dues
    tz = plant_tz(tenant)
    # The plant's last N days, today included (clock.last_plant_days).
    _first, _today, since, until = last_plant_days(days, tz=tz)
    # A returned unit shipped again isn't a delivery against demand: the original
    # shipment already counted (customer returns, user ruling 2026-11-30).
    rows = list((Parts.objects if units is None else units).filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, part_status="SHIPPED", customer_shipment__isnull=False,
        customer_shipment__is_voided=False, customer_shipment__shipped_at__gte=since,
        customer_shipment__shipped_at__lt=until, returned_from__isnull=True)
        .values_list("id", "order_id", "work_order__related_order_id",
                     "customer_shipment_id", "customer_shipment__shipped_at",
                     "work_order__order_line_id", "work_order__order_line__due_date",
                     "work_order_id", "work_order__expected_completion"))
    # A unit received for an order and shipped from another order's work order (a repair
    # core rebuilt on its teardown WO) is judged against the order's line it is dealt to,
    # else the order's due date — as the order page judges it; it read unmeasured.
    # Linked by the one rule (order_book.linked_units): a unit on a job of its own order
    # with no line read unmeasured.
    from Tracker.services.mes.order_book import linked_units
    linked_ids = set(linked_units(Parts.objects.filter(  # tenant-safe: ids from the rows above
        id__in=[r[0] for r in rows if r[1]])).values_list("id", flat=True))
    linked = {r[0]: r[1] for r in rows if r[0] in linked_ids}
    dues = linked_unit_dues(set(linked.values())) if linked else {}

    deliveries, unmeasured = {}, set()
    for pid, order_id, _wo_order, shipment, at, line, line_due, wo, wo_due in rows:
        if pid in linked:
            ln, order_due = dues.get(pid, (None, None))
            line, line_due, wo_due = (ln.id if ln else None, ln.due_date if ln else None, order_due)
            if line is None:
                wo = ("order", order_id)
        # One delivery per order line per shipment, as before; a work order with no
        # line is its own delivery rather than being folded into one.
        key = (shipment, "line", line) if line else (shipment, "wo", wo)
        due = line_due or wo_due
        if due is None:
            unmeasured.add(key)
            continue
        deliveries[key] = at.astimezone(tz).date() <= due  # the plant's day (S8)

    on_time = sum(1 for ok in deliveries.values() if ok)
    total = len(deliveries)
    return {"days": days, "deliveries": total, "on_time": on_time,
            "on_time_pct": round(on_time / total * 100, 1) if total else None,
            "unmeasured": len(unmeasured)}


def shipment_units(shipment):
    """The units on ``shipment`` — for a voided one, the units it had when voided."""
    from Tracker.models import Parts, RecordEdit
    if not shipment.is_voided:
        return list(shipment.parts.all())  # tenant-safe: reverse FK from a scoped shipment
    ids = RecordEdit.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=shipment.tenant, field_name="customer_shipment", old_value=str(shipment.id)
    ).values_list("object_id", flat=True)
    return list(Parts.objects.filter(tenant=shipment.tenant, id__in=list(ids))  # tenant-safe: explicit tenant filter
                .select_related("part_type", "work_order__related_order", "order").order_by("ERP_id"))


def shipment_lots(shipment):
    """The material lots on ``shipment`` — for a voided one, those it had when voided."""
    from Tracker.models import MaterialLot, RecordEdit
    if not shipment.is_voided:
        return list(shipment.material_lots.select_related("material", "material_type"))  # tenant-safe: reverse FK from a scoped shipment
    ids = RecordEdit.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=shipment.tenant, field_name="customer_shipment", old_value=str(shipment.id)
    ).values_list("object_id", flat=True)
    return list(MaterialLot.objects.filter(tenant=shipment.tenant, id__in=list(ids))  # tenant-safe: explicit tenant filter
                .select_related("material", "material_type"))


def shipped_quantity(lot, shipment) -> Decimal:
    """How much of ``lot`` went on ``shipment``. A whole remaining lot ships unsplit, so
    its received ``quantity`` can be more than went — the paperwork said 100 when 60
    shipped (supply round 1, S4). What went is recorded when it ships."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import MaterialLot, RecordEdit
    edit = (RecordEdit.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=lot.tenant, content_type=ContentType.objects.get_for_model(MaterialLot),
        object_id=lot.id, field_name="quantity_remaining",
        reason=f"Shipped on {shipment.shipment_number}").order_by("-edited_at").first())
    if edit is not None:
        try:
            return Decimal(edit.old_value)
        except (ArithmeticError, ValueError):
            pass
    return lot.quantity


def shipped_date(shipment) -> date:
    """The plant's day ``shipment`` left — not the UTC day (supply round 1, S8/S9)."""
    from Tracker.services.core.clock import plant_tz
    return shipment.shipped_at.astimezone(plant_tz(shipment.tenant)).date()
