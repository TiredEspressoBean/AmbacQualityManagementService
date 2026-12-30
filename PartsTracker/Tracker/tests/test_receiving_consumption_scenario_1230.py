"""Receiving to consumption, end to end in one plant (New York): an expected receipt; a
dock receipt with a partial reject and a split piece taken two deep; Z1.4 sampling that
tightens after rejects across several lots; stock accepted — ours and one customer-owned
lot; staging and picks for a job (taking another lot than suggested); consumption at
its step; a cycle-count adjustment; an opening-balance load.

After EVERY stage:
- on hand = the countable lots: available + reserved = our usable stock, lot by lot;
- customer stock never counts as ours (not in available, on hand, cover or the scorecard);
- the dock metrics and the supplier scorecard agree on receipts and rejects, opening
  balances out of both;
- the material outlook and CTP's material check agree on cover;
- nothing is picked beyond what's on hand;
- every lot traces back to its delivery, and every draw forward from it.

Failures are collected per stage and reported together. The clock is pinned (CTP's
buckets are months).
"""
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.utils import timezone

from Tracker.models import (
    BOM, BOMLine, Companies, Material, MaterialLot, Parts, PartTypes, Processes, ProcessStatus, ProcessStep,
    SamplingRuleSet, Steps, Tenant, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase

NY = ZoneInfo("America/New_York")
NOW = datetime(2027, 1, 5, 12, 0, tzinfo=NY)       # a Tuesday; CTP's target stays in January
TODAY = NOW.date()


class ReceivingConsumptionScenarioTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        Tenant.objects.filter(pk=self.tenant_a.pk).update(default_timezone="America/New_York")
        self.tenant_a.refresh_from_db()
        t = self.tenant_a
        self.supplier = Companies.objects.create(tenant=t, name="Bar Mill RC", is_supplier=True)
        self.customer = Companies.objects.create(tenant=t, name="Lakes RC", is_customer=True)
        self.bar = Material.objects.create(tenant=t, name="Bar RC", unit_of_measure="EA",
                                           purchase_lead_time_days=30)
        # Its receiving plan, with Z1.4 sampling for this supplier.
        from Tracker.services.qms.receiving_inspection import create_standalone_receiving_plan
        self.rip = create_standalone_receiving_plan(self.bar, user=self.user_a)
        SamplingRuleSet.objects.create(tenant=t, step=self.rip, supplier=self.supplier, name="Bar Z1.4",
                                       active=True, aql=Decimal("1.0"), inspection_level="II",
                                       severity="NORMAL", strategy="Z14")
        # A job that draws 2 bars per unit at its first step.
        self.pt = PartTypes.objects.create(tenant=t, name="ShaftRC", ID_prefix="S")
        self.process = Processes.objects.create(tenant=t, name="ShaftP", part_type=self.pt,
                                                status=ProcessStatus.APPROVED, is_current_version=True)
        self.cut = Steps.objects.create(tenant=t, name="CutRC", part_type=self.pt)
        ProcessStep.objects.create(process=self.process, step=self.cut, order=1, is_entry_point=True)
        bom = BOM.objects.create(tenant=t, part_type=self.pt, revision="A", bom_type='ASSEMBLY', status='RELEASED',
                                 is_current_version=True)
        BOMLine.objects.create(tenant=t, bom=bom, material=self.bar, quantity=Decimal(2), source='BUY',
                               consumed_at_step=self.cut, line_number=1)
        self.grant_tenant_permissions(self.user_a, t, ['view_materiallot', 'full_tenant_access'])
        self.failures = []
        self.picked = {}   # lot id -> qty picked and not yet drawn

    # --- helpers ----------------------------------------------------------------

    def _soft(self, stage, ok, msg):
        if not ok:
            self.failures.append(f"{stage}: {msg}")

    def _expect(self, qty, *, owner=None, promised=None):
        from Tracker.services.mes.material_lot import record_expected_receipt
        lot = record_expected_receipt(tenant=self.tenant_a, quantity=Decimal(qty), material=self.bar,
                                      supplier=None if owner else self.supplier,
                                      promised_date=promised or TODAY + timedelta(days=3))
        if owner is not None:
            MaterialLot.objects.filter(pk=lot.pk).update(owner=owner)
            lot.refresh_from_db()
        return lot

    def _receive(self, lot, qty=None):
        from Tracker.services.mes.material_lot import receive_expected_lot
        return receive_expected_lot(lot, received_by=self.user_a, received_date=TODAY,
                                    quantity=Decimal(qty) if qty is not None else None)

    def _inspect(self, lot, defectives):
        """Open its inspection, record the sample's defectives; returns the report."""
        from Tracker.services.qms.receiving_inspection import open_inspection, record_bulk
        lot.refresh_from_db()
        report = open_inspection(lot, self.user_a)
        record_bulk(report, defectives, self.user_a)
        report.refresh_from_db()
        return report

    def _accept(self, report):
        from Tracker.services.qms.receiving_inspection import accept
        accept(report, self.user_a)

    def _severity(self):
        from Tracker.services.qms.severity_switching import effective_severity
        from Tracker.services.qms.receiving_inspection import resolve_sampling_ruleset
        return effective_severity(self.rip, self.supplier, resolve_sampling_ruleset(self.rip, self.supplier))

    # --- the invariants -----------------------------------------------------------

    def _check(self, stage):
        from Tracker.services.mes.consumption import available_quantity, reserved_quantity
        from Tracker.services.mes.dock_metrics import dock_metrics
        from Tracker.services.mes.lot_trace import trace_lot
        from Tracker.services.qms.supplier_scorecard import compute_supplier_scorecard
        t = self.tenant_a
        lots = MaterialLot.objects.filter(tenant=t, material=self.bar, archived=False)
        ours = lots.usable(t, TODAY).our_stock()
        stock = sum((l.quantity_remaining for l in ours), Decimal(0))
        theirs = sum((l.quantity_remaining for l in lots.usable(t, TODAY).customer_property()), Decimal(0))

        # On hand = the countable lots; customer stock never ours.
        with mock.patch("django.utils.timezone.now", return_value=NOW):
            avail = available_quantity(self.bar.id, t)
            reserved = reserved_quantity(self.bar.id, t)
        self._soft(stage, avail + reserved == stock,
                   f"available {avail} + reserved {reserved} != our usable stock {stock} (customer's {theirs})")
        n = int(stage.split()[0][0])   # the stage number, for the not-vacuous guards below
        # Picks never exceed on hand — and at the picking stage there are picks to compare.
        if n == 5:
            self._soft(stage, bool(self.picked), "nothing picked to compare against on hand")
        for lot in lots:
            held = self.picked.get(lot.id, Decimal(0))
            self._soft(stage, held <= lot.quantity_remaining,
                       f"{lot.lot_number}: {held} picked, {lot.quantity_remaining} on hand")

        # Dock metrics = supplier scorecard (receipts, rejects), opening balances out of both.
        with mock.patch("django.utils.timezone.now", return_value=NOW):
            dock = dock_metrics(t, days=30, today=TODAY)
            card = compute_supplier_scorecard(self.supplier)
        # The dock counts every delivery across it, the customer's free issue too; the
        # mill's scorecard counts what we bought from it.
        free_issued = (MaterialLot.objects.filter(tenant=t, archived=False, parent_lot__isnull=True,
                                                  owner__isnull=False, received_date__isnull=False)
                       .exclude(status='ON_ORDER').count())
        self._soft(stage, dock['lots_received'] == card.lots_received + free_issued,
                   f"dock received {dock['lots_received']} != scorecard {card.lots_received} "
                   f"+ customer free issue {free_issued}")
        if n >= 2:   # a delivery has crossed the dock: the comparison isn't of two zeros
            self._soft(stage, card.lots_received > 0 and dock['lots_received'] > 0,
                       f"nothing received to compare (dock {dock['lots_received']}, scorecard {card.lots_received})")
        self._soft(stage, dock['lots_rejected'] == card.lots_rejected,
                   f"dock rejects {dock['lots_rejected']} != scorecard lots rejected {card.lots_rejected}")
        # PPM's pieces are ours only: what was rejected of our deliveries.
        ours_rejected = sum((l.quantity for l in MaterialLot.objects.filter(
            tenant=t, status='REJECTED', owner__isnull=True, import_signature="")), Decimal(0))
        self._soft(stage, Decimal(str(dock['pieces_rejected'])) == ours_rejected,
                   f"dock pieces rejected {dock['pieces_rejected']} != our rejected pieces {ours_rejected}")
        self.last_dock, self.last_card, self.last_stock = dock['lots_received'], card.lots_received, stock

        # Outlook and CTP agree on cover (once there's demand to plan).
        self._cover_check(stage)

        # Every lot traces back to its delivery, and every draw forward from it.
        from Tracker.models import MaterialUsage
        draws_compared = 0
        for lot in lots.filter(parent_lot__isnull=True).exclude(status='ON_ORDER'):
            tr = trace_lot(lot)
            drawn = {str(u) for u in MaterialUsage.objects.filter(lot__in=self._family(lot))
                     .values_list('id', flat=True)}
            traced = {f.get('usage_id') for f in tr.get('forward', []) if f.get('usage_id')}
            draws_compared += len(drawn)
            self._soft(stage, drawn <= traced,
                       f"{lot.lot_number}: draws {len(drawn)} not all in its forward trace ({len(traced)})")
            if lot.import_signature == "":
                back = tr.get('backward', {})
                self._soft(stage, bool(back.get('supplier') or lot.owner_id),
                           f"{lot.lot_number}: backward trace names no supplier")
        if n >= 6:   # the job has drawn: the forward trace was checked against real draws
            self._soft(stage, draws_compared > 0, "no draws to check the forward trace against")

    def _family(self, root):
        ids, frontier = {root.id}, [root.id]
        while frontier:
            frontier = list(MaterialLot.objects.filter(parent_lot_id__in=frontier).values_list('id', flat=True))
            ids |= set(frontier)
        return ids

    def _cover_check(self, stage):
        from Tracker.services.planning.rccp import build_capacity_load, capable_to_promise
        load = build_capacity_load(self.tenant_a, now=NOW)
        row = next((m for m in load.get('materials', []) if m.get('name') == self.bar.name), None)
        if row is None:
            return
        self.cover_checked += 1
        cover = row['series'][0]['remaining_cover']
        target = TODAY + timedelta(days=15)
        fits = int(cover // 2)   # units of the shaft the outlook says the bar covers
        if fits >= 0:
            ok = capable_to_promise(self.tenant_a, self.pt.id, max(fits, 1), target, now=NOW)
            if fits >= 1:
                self._soft(stage, not ok['material_short'],
                           f"outlook cover {cover} fits {fits} units; CTP says short {ok['material_short_items']}")
        over = capable_to_promise(self.tenant_a, self.pt.id, fits + 1, target, now=NOW)
        self._soft(stage, over['material_short'],
                   f"outlook cover {cover} fits {fits} units; CTP accepts {fits + 1} without a material short")

    # --- the scenario -----------------------------------------------------------------

    def test_receiving_through_consumption_holds(self):
        import traceback
        self.cover_checked = 0
        try:
            self._scenario()
        except Exception as e:   # a stage that can't go on: reported with what came before it
            where = traceback.extract_tb(e.__traceback__)
            line = next((fr.lineno for fr in reversed(where) if fr.filename == __file__), None)
            self.failures.append(f"STOPPED at line {line}: {type(e).__name__}: {e}")
        # The cover check ran once the job gave the outlook demand (stages 5–8), not vacuously.
        self._soft("end", self.cover_checked >= 4, f"the outlook/CTP cover check ran {self.cover_checked} times")
        self.assertFalse(self.failures, "\n" + "\n".join(self.failures))

    def _scenario(self):
        from Tracker.services.mes.material_lot import split_material_lot
        from Tracker.services.qms.lot_reject import reject_lot

        # 1. An expected receipt.
        first = self._expect(200)
        self._check("1 expected")

        # 2. At the dock: received; its inspection rejects 10 of it (the rest accepted);
        # then a piece split off, and a piece of that piece.
        self._receive(first)
        report = self._inspect(first, defectives=0)
        reject_lot(report, self.user_a, rejected_quantity=Decimal(10), description="Bent")
        first.refresh_from_db()
        piece = split_material_lot(first, Decimal(60), reason="To the saw")
        piece2 = split_material_lot(piece, Decimal(20), reason="Half a bundle")
        self._soft("2", piece2.parent_lot_id == piece.id and piece.parent_lot_id == first.id,
                   "the split pieces don't chain back to the delivery")
        self._check("2 received, partial reject, split")

        # 3. More lots from the mill: two rejected out of the next lots tightens sampling.
        severities = []
        for defects in (5, 0, 5):
            lot = self._receive(self._expect(200))
            rep = self._inspect(lot, defectives=defects)
            if rep.status == 'PASS':
                self._accept(rep)
            else:
                reject_lot(rep, self.user_a, whole_lot=True, description="Out of spec")
            severities.append(self._severity())
        self._soft("3", severities[-1] == "TIGHTENED",
                   f"two rejects in the last lots, sampling reads {severities}")
        self._check("3 switching")

        # 4. To stock: one more lot of ours, and one the customer sent (free issue).
        ours = self._receive(self._expect(100))
        self._accept(self._inspect(ours, defectives=0))
        free = self._expect(50, owner=self.customer)
        self._receive(free)
        free.refresh_from_db()
        from Tracker.services.mes import inventory
        if free.status == 'RECEIVED':
            inventory.mark_awaiting_inspection(free)
            inventory.mark_lot_accepted(free)
        self._check("4 stock")

        # 5. A job for 10 shafts (20 bars): staged and picked — the picker takes another
        # lot than the one the list suggests.
        from Tracker.services.mes.staging import record_pick
        from Tracker.services.mes.work_order import plan_work_order
        self.job = plan_work_order(tenant=self.tenant_a, process=self.process, quantity=10, auto_explode=False)
        # A second job, planned but not yet picked: demand on the bar to the end, so the
        # outlook/CTP cover check has something to compare at every later stage.
        plan_work_order(tenant=self.tenant_a, process=self.process, quantity=5, auto_explode=False)
        ours.refresh_from_db()
        record_pick(self.tenant_a, self.job.id, self.cut.id, self.bar.id, Decimal(20),
                    [{'lot_id': str(ours.id), 'lot_number': ours.lot_number, 'qty': '20'}], self.user_a,
                    qty_required=Decimal(20))
        self.picked[ours.id] = Decimal(20)
        # The picker took another lot than first-expiry-first suggests (the older
        # delivery): the reservation is on the lot actually taken.
        from Tracker.services.mes.consumption import reserved_by_lot
        with mock.patch("django.utils.timezone.now", return_value=NOW):
            held = {str(k): v for k, v in reserved_by_lot(('MATERIAL', self.bar.id), self.tenant_a).items()}
        self._soft("5", held.get(str(ours.id), 0) == 20 and not held.get(str(first.id)),
                   f"the reservation isn't on the lot taken: {held}")
        self._check("5 picked")

        # 6. Consumed at the step, unit by unit.
        from Tracker.services.mes.consumption import consume_for_step
        for part in Parts.objects.filter(work_order=self.job):
            consume_for_step(part, self.cut, self.user_a)
        self.picked.clear()
        # Drawn from the lot taken, so its trace leads to these shafts.
        from Tracker.models import MaterialUsage
        drawn_from = set(MaterialUsage.objects.filter(work_order=self.job).values_list('lot_id', flat=True))
        self._soft("6", drawn_from == {ours.id}, f"the job drew from {drawn_from}, not the lot picked")
        self._check("6 consumed")

        # 7. A cycle count finds the shelf 3 short on the accepted delivery.
        from Tracker.services.mes.cycle_count import apply_count, record_count, start_count, submit_count
        count = start_count(self.tenant_a, self.user_a, material=self.bar.id)
        entries = []
        for ln in count.lines:
            counted = ln.get('expected')
            if ln.get('id') == str(first.id):
                counted = Decimal(str(counted)) - 3
            entries.append({'id': ln.get('id'), 'kind': ln.get('kind'), 'counted': str(counted)})
        record_count(count, entries)
        submit_count(count, self.user_a)
        count.refresh_from_db()
        apply_count(count, self.user_a, note="shelf short",
                    reasons={f"{ln['kind']}:{ln['id']}": ('SCRAPPED' if ln.get('id') == str(first.id)
                                                          else 'COUNT_ERROR') for ln in count.lines})
        self._check("7 counted")

        # 8. An opening balance loaded for stock that was here before the system.
        from Tracker.services.mes.stock_import import import_stock_rows
        before = (self.last_dock, self.last_card, self.last_stock)
        out = import_stock_rows(tenant=self.tenant_a, user=self.user_a, rows=[{
            'item': self.bar.name, 'lot_number': 'OB-RC-1', 'quantity': '40', 'unit': 'EA',
            'received_date': str(TODAY)}])   # as the sheet reads (stock_import.FIELD_MAP)
        self._soft("8", MaterialLot.objects.filter(lot_number='OB-RC-1').exists(),
                   f"the opening balance didn't load ({out})")
        self._check("8 opening balance")
        # Out of the dock's receipts and the scorecard both; on hand all the same.
        self._soft("8", (self.last_dock, self.last_card) == before[:2],
                   f"the opening balance moved receipts: dock/scorecard {before[:2]} -> "
                   f"{(self.last_dock, self.last_card)}")
        self._soft("8", self.last_stock == before[2] + 40,
                   f"on hand {before[2]} -> {self.last_stock}, the opening balance's 40 not in it")
