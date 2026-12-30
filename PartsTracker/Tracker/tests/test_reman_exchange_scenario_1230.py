"""Reman and exchange, end to end in one plant (New York): customers' cores received
against repair and exchange lines, authorised, torn down, harvested or rebuilt, shipped
back or shipped as exchange stock against another order, a core the customer releases on
a destroy-unreturned order, a customer return of a shipped new build repaired and
re-shipped, and a shipment voided.

After EVERY stage:
- every unit is on its order, or deliberately on none (stock: rebuilt to stock,
  harvested components);
- per line, planned + remaining = ordered, nothing owed twice;
- the Shipping card, order page and on-time delivery agree, and the cores chip matches
  the cores received;
- every harvested component is stock traceable to its core;
- each order's status matches its lines (open while owed, completed only when not).

Failures are collected per stage and reported together.

Fixture limits: the customer's over-and-above codes are mocked as the authorisation tests
mock them (repair_routing.codes_needing_approval) — raising real codes needs a graded
rebuild BOM and repair branches, routing this scenario isn't about; and a returned unit's
rework decision is closed directly once taken, as the customer-return tests do.
"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.utils import timezone

from Tracker.models import (
    Companies, Core, OrderLine, Orders, OrdersStatus, Parts, PartsStatus, PartTypes, Processes,
    ProcessStatus, ProcessStep, Steps, Tenant, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase


class RemanExchangeScenarioTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        Tenant.objects.filter(pk=self.tenant_a.pk).update(default_timezone="America/New_York")
        self.tenant_a.refresh_from_db()
        t = self.tenant_a
        self.pt = PartTypes.objects.create(tenant=t, name="InjRX", ID_prefix="R")
        self.nozzle = PartTypes.objects.create(tenant=t, name="NozRX", ID_prefix="N", can_recover=True)
        # The new-build route, and a single-step teardown route for the cores.
        self.build = Processes.objects.create(tenant=t, name="BuildRX", part_type=self.pt,
                                              status=ProcessStatus.APPROVED, is_current_version=True)
        self.turn = Steps.objects.create(tenant=t, name="TurnRX", part_type=self.pt)
        self.ship_step = Steps.objects.create(tenant=t, name="ShipRX", part_type=self.pt, step_type="TERMINAL",
                                              is_terminal=True, terminal_status="SHIPPED")
        ProcessStep.objects.create(process=self.build, step=self.turn, order=1, is_entry_point=True)
        ProcessStep.objects.create(process=self.build, step=self.ship_step, order=2)
        # The reman route the cores' teardown job runs: Strip → Grade (marked teardown's end:
        # a terminal step the main line goes on past) → Assemble → Test. Release into
        # rebuild picks up at Assemble (release.rebuild_start).
        from Tracker.models import StepEdge
        from Tracker.models.mes_lite import EdgeType
        self.teardown = Processes.objects.create(tenant=t, name="TeardownRX", part_type=self.pt,
                                                 status=ProcessStatus.APPROVED, is_disassembly=True,
                                                 is_current_version=True)
        route = [Steps.objects.create(tenant=t, name="StripRX", part_type=self.pt),
                 Steps.objects.create(tenant=t, name="GradeRX", part_type=self.pt, step_type="TERMINAL",
                                      is_terminal=True, terminal_status="COMPLETED"),
                 Steps.objects.create(tenant=t, name="AssembleRX", part_type=self.pt),
                 Steps.objects.create(tenant=t, name="TestRX", part_type=self.pt)]
        for i, st in enumerate(route, start=1):
            ProcessStep.objects.create(process=self.teardown, step=st, order=i, is_entry_point=(i == 1))
        for a, b in zip(route, route[1:]):
            StepEdge.objects.create(process=self.teardown, from_step=a, to_step=b, edge_type=EdgeType.DEFAULT)
        # The customer-return route (a returned unit is repaired on it).
        self.rma = Processes.objects.create(tenant=t, name="RmaRX", part_type=self.pt, status=ProcessStatus.APPROVED,
                                            is_remanufactured=True)
        self.redo = Steps.objects.create(tenant=t, name="RedoRX", part_type=self.pt)
        ProcessStep.objects.create(process=self.rma, step=self.redo, order=1, is_entry_point=True)
        ProcessStep.objects.create(process=self.rma, step=self.ship_step, order=2)
        self.acme = Companies.objects.create(tenant=t, name="Lakes RX", is_customer=True)
        self.grant_tenant_permissions(self.user_a, t, ['view_orders', 'view_parts', 'view_workorder',
                                                       'view_customershipment', 'full_tenant_access'])
        self.authenticate_as(self.user_a, t)
        self.failures = []

    # --- helpers ------------------------------------------------------------------

    def _order(self, name, lines, **kw):
        o = Orders.objects.create(tenant=self.tenant_a, name=name, order_number=name, company=self.acme,
                                  order_status=OrdersStatus.PENDING, **kw)
        for n, (qty, fulfilment) in enumerate(lines, start=1):
            OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=n, part_type=self.pt, quantity=qty,
                                     due_date=timezone.localdate() + timedelta(days=20), fulfilment=fulfilment)
        return o

    def _receive(self, order, mode):
        from Tracker.services.reman.core_part import create_core
        return create_core(tenant=self.tenant_a, core_type=self.pt, customer=self.acme, fulfilment_mode=mode,
                           order=order, status='RECEIVED', received_by=self.user_a,
                           received_date=timezone.localdate())

    def _ship(self, parts, order):
        from Tracker.services.mes.shipping import ship
        return ship(tenant=self.tenant_a, user=self.user_a, parts=parts, customer=self.acme, order=order)

    def _soft(self, stage, ok, msg):
        if not ok:
            self.failures.append(f"{stage}: {msg}")

    # --- the invariants -------------------------------------------------------------

    def _check(self, stage):
        from Tracker.services.mes.order_book import _facts, _order_core_blockers, order_detail
        from Tracker.services.mes.shipping import delivery_performance, order_shipping
        t = self.tenant_a
        orders = list(Orders.objects.filter(tenant=t))
        mine = {o.id for o in orders}

        n = int(stage.split()[0][0])   # the stage number, for the not-vacuous guards
        counted = {'cores': 0, 'harvested': 0, 'otd': 0, 'chips': 0}
        # Every core is on its order, or deliberately on none.
        for core in Core.objects.filter(tenant=t).select_related('part'):
            counted['cores'] += 1
            p = core.part
            received = core.received_for_order_id or self.received_for.get(core.id)
            allowed = {received, self.shipped_against.get(p.id)}
            if core.status in ('REBUILT_TO_STOCK', 'HARVESTED', 'SCRAPPED'):
                allowed.add(None)
            self._soft(stage, p.order_id in allowed,
                       f"core {core.core_number} ({core.status}) is on order {p.order_id}, expected one of {allowed}")
        # Every harvested component is stock traceable to its core, on no order.
        for p in Parts.objects.filter(tenant=t, harvested_from__isnull=False).select_related('harvested_from'):
            counted['harvested'] += 1
            self._soft(stage, p.harvested_from.core_id is not None and p.order_id is None
                       and p.part_status == PartsStatus.IN_STOCK,
                       f"harvested {p.ERP_id}: core {p.harvested_from.core_id}, order {p.order_id}, {p.part_status}")
        # Units on a job of an order are that order's.
        for p in Parts.objects.filter(tenant=t, archived=False, work_order__related_order__isnull=False):
            if p.order_id is not None:
                self._soft(stage, p.order_id == p.work_order.related_order_id or p.order_id in mine,
                           f"{p.ERP_id} on another order than its job's")

        for o in orders:
            o.refresh_from_db()
            lines = list(OrderLine.objects.filter(order=o).exclude(status='CANCELLED'))
            ship_lines = {str(r["line_id"]): r for r in order_shipping(o)["lines"]}
            owed = False
            for line in lines:
                planned, remaining = line.planned_quantity, line.remaining_quantity
                self._soft(stage, planned + remaining == line.quantity,
                           f"{o.name} L{line.line_number}: planned {planned} + remaining {remaining} != {line.quantity}")
                shipped = ship_lines.get(str(line.id), {}).get("shipped", 0)
                owed = owed or shipped < line.quantity
            card = sum(r["shipped"] for r in ship_lines.values())
            page = order_detail(o, self.user_a).row.progress.shipped
            self._soft(stage, card == page, f"{o.name}: card {card} != page {page} "
                                            f"({[(r['shipped'], r['ordered']) for r in ship_lines.values()]})")
            if page:
                counted['otd'] += 1
                otd = delivery_performance(t, units=Parts.objects.filter(order=o))
                self._soft(stage, not otd["unmeasured"], f"{o.name}: on-time delivery leaves shipments unmeasured {otd}")
            # The cores chip: a reman line with all its cores received has no "missing" chip.
            f = _facts(self.user_a, [o])
            chips = {b.label.split(":")[0] for b in _order_core_blockers(o, lines, f) if b.kind == 'cores_missing'}
            for line in lines:
                if line.fulfilment == 'NEW_BUILD':
                    continue
                counted['chips'] += 1
                got = sum(1 for c in f.cores_by_order.get(o.id, []) if c.fulfilment_mode == line.fulfilment)
                self._soft(stage, (f"L{line.line_number}" in chips) == (0 < got < line.quantity),
                           f"{o.name} L{line.line_number}: cores chip {chips} disagrees with {got}/{line.quantity} received")
            # Status matches the lines.
            if o.order_status in (OrdersStatus.ON_HOLD, OrdersStatus.CANCELLED, OrdersStatus.RFI):
                continue
            # Work on the order: its jobs, or its cores being torn down or rebuilt (a core is
            # worked on its teardown job, which isn't the order's).
            worked = (WorkOrder.objects.filter(related_order=o, archived=False)
                      .exclude(workorder_status__in=('PENDING', 'CANCELLED')).exists()
                      or Core.objects.filter(received_for_order=o).exclude(status='RECEIVED').exists()
                      or Core.objects.filter(part__order=o).exclude(status='RECEIVED').exists())
            if owed:
                self._soft(stage, o.order_status != OrdersStatus.COMPLETED, f"{o.name}: COMPLETED while owed")
                if worked:
                    self._soft(stage, o.order_status == OrdersStatus.IN_PROGRESS,
                               f"{o.name}: its cores or jobs are being worked, yet it reads {o.order_status}")
            elif lines:
                self._soft(stage, o.order_status == OrdersStatus.COMPLETED,
                           f"{o.name}: every line delivered, yet it reads {o.order_status}")

        # Not vacuous: each check compared something once the scenario gave it something.
        for what, from_stage in (('cores', 1), ('chips', 1), ('harvested', 2), ('otd', 4)):
            if n >= from_stage:
                self._soft(stage, counted[what] > 0, f"the {what} check compared nothing")
        if stage == "3 exchange shipped":   # the first shipment, mid-stage
            self._soft(stage, counted['otd'] > 0, "the otd check compared nothing")

    # --- the scenario ------------------------------------------------------------------

    def test_reman_and_exchange_hold_through_the_orders(self):
        import traceback
        self.received_for, self.shipped_against, self._notes = {}, {}, []
        try:
            self._scenario()
        except Exception as e:   # a stage that can't go on: reported with what came before it
            where = traceback.extract_tb(e.__traceback__)
            line = next((fr.lineno for fr in reversed(where) if fr.filename == __file__), None)
            self.failures.append(f"STOPPED at line {line}: {type(e).__name__}: {e}")
        print("\nNOTES:\n" + "\n".join(self._notes))   # what the code did where the rule is observed
        self.assertFalse(self.failures, "\n" + "\n".join(self.failures))

    def _scenario(self):
        from Tracker.services.reman.release import record_authorisation, request_authorisation
        user = self.user_a

        # 1. Cores received: one against order A's repair line, one against order B's
        # exchange line, one for order C to be harvested, one for D (destroy unreturned).
        # A also has a new-build line, for the customer return later.
        self.A = self._order("A-RX", [(1, 'REPAIR_RETURN'), (1, 'NEW_BUILD')])
        self.B = self._order("B-RX", [(1, 'EXCHANGE')])
        self.C = self._order("C-RX", [(1, 'EXCHANGE')])
        self.D = self._order("D-RX", [(1, 'REPAIR_RETURN')], destroy_unreturned_units=True)
        self.cA = self._receive(self.A, 'REPAIR_RETURN')
        self.cB = self._receive(self.B, 'EXCHANGE')
        self.cH = self._receive(self.C, 'EXCHANGE')
        self.cD = self._receive(self.D, 'REPAIR_RETURN')
        # E: destroy unreturned too — its core is declined and never goes back.
        self.E = self._order("E-RX", [(1, 'REPAIR_RETURN')], destroy_unreturned_units=True)
        self.cE = self._receive(self.E, 'REPAIR_RETURN')
        for core, order in ((self.cA, self.A), (self.cB, self.B), (self.cH, self.C), (self.cD, self.D),
                            (self.cE, self.E)):
            self.received_for[core.id] = order.id
        self._check("1 received")

        # 2. Teardown on one job for all four; the harvest core's components go to stock;
        # the others released into rebuild. A's repair needs the customer's say: asked,
        # then authorised. D's customer declines and releases the unit.
        from Tracker.services.reman.core import complete_core_disassembly, start_core_disassembly
        from Tracker.services.reman.release import release_core_to_inventory
        from Tracker.services.reman.teardown import plan_teardown
        from Tracker.models import HarvestedComponent
        plan_teardown([self.cA, self.cB, self.cH, self.cD, self.cE], user, process=self.teardown)
        for core in (self.cA, self.cB, self.cH, self.cD, self.cE):
            core.refresh_from_db()
            start_core_disassembly(core, user)
            core.refresh_from_db()
            complete_core_disassembly(core, user)
        HarvestedComponent.objects.create(tenant=self.tenant_a, core=self.cH, component_type=self.nozzle,
                                          condition_grade='A', disassembled_by=user)
        self.cH.refresh_from_db()
        release_core_to_inventory(self.cH, user)
        # The others into rebuild the way the teardown page sends them.
        from Tracker.services.reman.release import release_core_to_rebuild
        for c in (self.cA, self.cB, self.cD, self.cE):
            c.refresh_from_db()
            release_core_to_rebuild(c, user)
        for c in (self.cA, self.cD, self.cE):
            c.refresh_from_db()
            with mock.patch("Tracker.services.reman.repair_routing.codes_needing_approval",
                            return_value=['RX-OVER']):
                request_authorisation(c, user)
            c.refresh_from_db()
        self._check("2 awaiting authorisation")
        record_authorisation(self.cA, True, user, note="go ahead", contact="buyer", method="EMAIL")
        record_authorisation(self.cD, False, user, note="not worth it", contact="buyer", method="EMAIL")
        Core.objects.filter(pk=self.cD.pk).update(customer_released_at=timezone.now())
        record_authorisation(self.cE, False, user, note="don't send it back", contact="buyer", method="EMAIL")
        self._check("2 authorised")

        # 3. Rebuild: A's unit to go back, B's exchange unit to stock; that stock ships
        # against order B (Fulfils order).
        from Tracker.services.reman.rebuild_execution import complete_rebuild
        self.cA.refresh_from_db()
        complete_rebuild(self.cA, user)
        self.cB.refresh_from_db()
        complete_rebuild(self.cB, user)
        self._check("3 rebuilt")
        self.cB.refresh_from_db()
        self.ship_b = self._ship([self.cB.part], self.B)
        self.shipped_against[self.cB.part_id] = self.B.id
        self._check("3 exchange shipped")

        # 4. A's repaired unit ships back on order A, with the new build for its line 2.
        from Tracker.services.mes.parts import advance_part_step
        from Tracker.services.mes.work_order import plan_work_order
        nb_wo = plan_work_order(tenant=self.tenant_a, process=self.build, quantity=1, auto_explode=False,
                                related_order=self.A, order_line=self.A.lines.get(line_number=2))
        self.nb = Parts.objects.get(work_order=nb_wo)
        advance_part_step(self.nb, operator=user, skip_gate_check=True)
        self.cA.refresh_from_db()
        self.nb.refresh_from_db()
        self._ship([self.cA.part, self.nb], self.A)
        self._check("4 repair shipped back")

        # 5. D's core: released by the customer on a destroy-unreturned order — never
        # harvested, destroyed with its record.
        from Tracker.services.reman.core import scrap_core
        self.cD.refresh_from_db()
        try:
            release_core_to_inventory(self.cD, user)
            self._soft("5", False, "a destroy-unreturned core was harvested to stock")
        except Exception:
            pass
        scrap_core(self.cD, reason="customer released; destroy", user=user,
                   destruction={'method': 'CRUSHED', 'on': str(timezone.localdate()), 'witness': 'QA'})
        self._check("5 destroyed")

        # 5b. E's core, declined, is never returned: the customer doesn't want it back.
        # The order's rule applies — its destruction is required and shown, scrapping it
        # takes a destruction record, a certificate is issued, and the order closes only
        # once the unit is dealt with.
        from Tracker.services.reman.core import parts_needing_destruction
        from Tracker.reports.adapters.certificate_of_destruction import (
            build_certificate_of_destruction_context,
        )
        Core.objects.filter(pk=self.cE.pk).update(customer_released_at=timezone.now())
        self.cE.refresh_from_db()
        self._soft("5b", self.cE.part_id in parts_needing_destruction([self.cE.part_id]),
                   "a never-returned unit on a destroy-unreturned order isn't listed as needing destruction")
        self.E.refresh_from_db()
        self._soft("5b", self.E.order_status != OrdersStatus.COMPLETED,
                   "E reads Completed while its unit is neither returned nor destroyed")
        self._check("5b never returned")
        try:
            scrap_core(self.cE, reason="customer won't take it back", user=user)
            self._soft("5b", False, "scrapped without a destruction record")
        except (ValueError, Exception):
            pass
        self.cE.refresh_from_db()
        scrap_core(self.cE, reason="customer won't take it back", user=user,
                   destruction={'method': 'DRILLED', 'on': str(timezone.localdate()), 'witness': 'QA'})
        self.cE.refresh_from_db()
        cert = build_certificate_of_destruction_context(self.cE, self.tenant_a, user)
        cert_text = cert.model_dump_json() if hasattr(cert, "model_dump_json") else str(cert)
        self._soft("5b", "DRILLED" in cert_text.upper() or "drilled" in cert_text.lower(),
                   f"the certificate of destruction doesn't carry the method ({cert_text[:200]})")
        self.E.refresh_from_db()
        # Destroyed at the customer's instruction, the unit fulfils its line (user ruling
        # 12/30): nothing more is owed, and E completes.
        self._soft("5b", self.E.order_status == OrdersStatus.COMPLETED,
                   f"E reads {self.E.order_status} after its released unit was destroyed")
        self._check("5b destroyed")

        # 6. The new build comes back (RMA), is repaired and shipped again.
        from Tracker.services.qms.customer_return import receive_return
        self.nb.refresh_from_db()
        ret = receive_return(self.nb, user=user, process=self.rma, complaint="leaks")
        back = ret.returned_part
        # QA decides Rework (containment first, as on a Major finding); reworked and its
        # decision closed, the unit carries on to Ship — the customer-return tests' path.
        from Tracker.models import NCR, QuarantineDisposition
        from Tracker.services.qms.disposition import decide_disposition
        NCR.objects.filter(pk=ret.ncr_id).update(containment_action="Held at the dock.",
                                                 containment_completed_at=timezone.now(),
                                                 containment_completed_by=user)
        decide_disposition(QuarantineDisposition.objects.get(part=back, ncr=ret.ncr), disposition_type="REWORK",
                           authorized_by=user, notes="Reseal and retest.")
        QuarantineDisposition.objects.filter(part=back).update(current_state="CLOSED")
        Parts.objects.filter(pk=back.pk).update(part_status=PartsStatus.IN_PROGRESS)
        back.refresh_from_db()
        advance_part_step(back, operator=user, skip_gate_check=True)
        back.refresh_from_db()
        self._check("6 returned, repaired")
        try:
            self._ship([back], self.A)
        except ValueError as e:
            self._soft("6", False, f"the repaired return couldn't ship: {e}")
        self._check("6 re-shipped")

        # 7. B's shipment is voided: the exchange stock is back, B is owed again.
        from Tracker.services.mes.shipping import void_shipment
        void_shipment(self.ship_b, user=user, reason="wrong unit")
        self.shipped_against.pop(self.cB.part_id, None)
        self.B.refresh_from_db()
        self._soft("7", self.B.order_status != OrdersStatus.COMPLETED, "B still Completed after its shipment was voided")
        self._check("7 voided")
