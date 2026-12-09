"""Reports hunt, 2026-12-09 (Batch 23): regression tests for the fixes.

One class per finding; each docstring names the hunt id. Context is asserted from the
adapter; the templates' new branches are compiled from the sample fixtures with the
new fields filled in.
"""
import json
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
from pathlib import Path

from django.test import SimpleTestCase

from Tracker.models import (
    CAPA, MaterialLot, NCR, Parts, PartTypes, Processes, ProcessStep, QualityReports,
    StepExecution, Steps, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase, make_disposition
from Tracker.tests.test_customer_shipping import _Fixture as _ShippingFixture

FIXTURES = Path(__file__).resolve().parent.parent / "reports" / "tests" / "fixtures"


def _render(template, fixture, **overrides) -> bytes:
    from Tracker.reports.services.typst_generator import generate_typst_pdf
    data = json.loads((FIXTURES / f"{fixture}.json").read_text(encoding="utf-8"))
    data.update(overrides)
    return generate_typst_pdf(template, data)


def _lot(tenant, number, **fields):
    fields.setdefault("quantity", Decimal(10))
    fields.setdefault("quantity_remaining", fields["quantity"])
    fields.setdefault("unit_of_measure", "EA")
    return MaterialLot.objects.create(tenant=tenant, lot_number=number,
                                      material_description="Seal kit", **fields)


# ---------------------------------------------------------------------------
# Traveler — T1..T4 and archived dispositions
# ---------------------------------------------------------------------------

class _TravelerFixture(TenantTestCase):
    def setUp(self):
        super().setUp()
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Nozzle")
        process = Processes.objects.create(tenant=self.tenant_a, name="Build", part_type=pt)
        self.step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Flow Test")
        ProcessStep.objects.create(process=process, step=self.step, order=1)
        self.wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-R", quantity=2,
                                           process=process,
                                           workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.part = Parts.objects.create(tenant=self.tenant_a, ERP_id="SN-1", part_type=pt,
                                         work_order=self.wo, step=self.step)
        self.other = Parts.objects.create(tenant=self.tenant_a, ERP_id="SN-2", part_type=pt,
                                          work_order=self.wo, step=self.step)

    def _ctx(self, part=None):
        from Tracker.reports.adapters.work_order_traveler import WorkOrderTravelerAdapter
        params = {"id": self.wo.id, **({"part": part.id} if part else {})}
        return WorkOrderTravelerAdapter().build_context(params, self.user_a, self.tenant_a)

    def _row(self):
        return next(o for o in self._ctx(self.part).operations if o.step_name == self.step.name)

    def _visit(self, n):
        return StepExecution.objects.create(tenant=self.tenant_a, part=self.part, step=self.step,
                                            visit_number=n, status="COMPLETED",
                                            completed_by=self.user_a)

    def _report(self, ex, status, **extra):
        return QualityReports.objects.create(tenant=self.tenant_a, part=self.part, step=self.step,
                                             step_execution=ex, status=status,
                                             detected_by=self.user_a, **extra)


class TravelerPlantDateTests(_TravelerFixture):
    """T1: 'M/D' was read off the UTC datetime — an evening sign-off in New York printed
    tomorrow's date."""

    def test_an_evening_in_new_york_prints_that_evenings_date(self):
        from Tracker.models import Tenant
        from Tracker.reports.adapters.work_order_traveler import _short_date
        Tenant.objects.filter(pk=self.tenant_a.pk).update(default_timezone="America/New_York")
        # 20:30 on 12/8 in New York is 01:30 on 12/9 UTC.
        evening = datetime(2026, 12, 9, 1, 30, tzinfo=dt_timezone.utc)
        self.assertEqual(_short_date(evening), "12/8")


class TravelerVisitVerdictTests(_TravelerFixture):
    """T2: a unit that failed visit 1 and passed its re-inspection printed REJ.
    T3: a voided false FAIL outranked its PASS re-capture."""

    def test_the_latest_visits_verdict_prints(self):
        self._report(self._visit(1), "FAIL")
        self._report(self._visit(2), "PASS")
        self.assertEqual(self._row().acc_rej, "ACC")

    def test_a_voided_fail_doesnt_print(self):
        ex = self._visit(1)
        self._report(ex, "FAIL", archived=True)
        self._report(ex, "PASS")
        self.assertEqual(self._row().acc_rej, "ACC")


class TravelerNcrNumberTests(_TravelerFixture):
    """T4: the "NCR #" box printed the disposition's own number. Plausible: a deleted
    (archived) disposition still printed and counted as an open NCR."""

    def test_the_ncr_number_prints(self):
        d = make_disposition(tenant=self.tenant_a, part=self.part, description="Leak")
        [line] = self._ctx(self.part).nonconformances
        self.assertTrue(line.startswith(d.ncr.ncr_number), line)

    def test_an_archived_disposition_is_left_off(self):
        d = make_disposition(tenant=self.tenant_a, part=self.part, description="Mistake")
        type(d).unscoped.filter(pk=d.pk).update(archived=True)  # tenant-safe: fixture, by pk
        self.assertEqual(self._ctx(self.part).nonconformances, [])
        self.assertEqual([(s.serial, s.open_ncrs) for s in self._ctx().serials],
                         [("SN-1", 0), ("SN-2", 0)])


# ---------------------------------------------------------------------------
# Hold tag — H1..H3 and "placed by" on a split child
# ---------------------------------------------------------------------------

class HoldTagTests(TenantTestCase):
    def _lot_tag(self, lot):
        from Tracker.reports.adapters.hold_tag import build_lot_tag
        lot.refresh_from_db()
        return build_lot_tag(lot, self.tenant_a)

    def test_a_closed_ncr_isnt_named_on_a_lot_held_for_something_else(self):
        """H1: the tag fell back to the latest closed disposition and sent people to it."""
        lot = _lot(self.tenant_a, "L-H1", status="QUARANTINE", hold_reason="AWAITING_COC",
                   hold_reasons=["AWAITING_COC"])
        make_disposition(tenant=self.tenant_a, material_lot=lot, current_state="CLOSED",
                         description="Old finding")
        ctx = self._lot_tag(lot)
        self.assertIsNone(ctx.record_number)
        self.assertEqual(ctx.heading, "HOLD")

    def test_a_rejected_lot_still_names_the_decision_behind_it(self):
        lot = _lot(self.tenant_a, "L-H1R", status="REJECTED")
        d = make_disposition(tenant=self.tenant_a, material_lot=lot, current_state="CLOSED",
                             description="Out of spec")
        self.assertEqual(self._lot_tag(lot).record_number, d.ncr.ncr_number)

    def test_hold_reasons_read_as_the_app_says_them(self):
        """H2: the tag kept its own copy of the hold labels, and it had drifted."""
        from Tracker.services.qms.lot_holds import HOLD_LABELS
        lot = _lot(self.tenant_a, "L-H2", status="QUARANTINE", hold_reason="PART_UNAPPROVED",
                   hold_reasons=["PART_UNAPPROVED", "MANUAL"])
        self.assertEqual(self._lot_tag(lot).reasons,
                         [HOLD_LABELS["PART_UNAPPROVED"], HOLD_LABELS["MANUAL"]])

    def test_a_part_tag_says_where_the_part_is(self):
        """H3: a part's tag never filled its location."""
        from Tracker.models import StorageLocation
        from Tracker.reports.adapters.hold_tag import build_part_tag
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Body")
        cage = StorageLocation.objects.create(tenant=self.tenant_a, name="MRB cage")
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id="SN-H3", part_type=pt,
                                    part_status="QUARANTINED", location=cage)
        self.assertEqual(build_part_tag(part, self.tenant_a).location, "MRB cage")

    def test_a_split_childs_tag_names_who_held_the_lot(self):
        """Plausible: a split child is born held, so its tag named whoever split it."""
        from auditlog.context import set_actor
        from Tracker.models import User
        from Tracker.services.mes.material_lot import split_material_lot
        splitter = User.objects.create_user(username="splitter", email="split@x.test",
                                            password="x", tenant=self.tenant_a)
        lot = _lot(self.tenant_a, "L-SPL", status="RECEIVED")
        with set_actor(self.user_a):
            lot.status, lot.hold_reason, lot.hold_reasons = "QUARANTINE", "MANUAL", ["MANUAL"]
            lot.save()
        with set_actor(splitter):
            child = split_material_lot(lot, Decimal(3), reason="half to the cage")
        self.assertEqual(self._lot_tag(child).placed_by, self.user_a.email)


# ---------------------------------------------------------------------------
# Receiving inspection record — R1, R2
# ---------------------------------------------------------------------------

class ReceivingRecordAnswerTests(SimpleTestCase):
    """R1: a structured capture printed as str() of its JSON — drawings and all."""

    def test_signatures_read_as_names_never_drawings(self):
        from Tracker.reports.adapters.receiving_inspection_record import _structured_answer
        text = _structured_answer("signatures", {
            "detected": {"display_name": "Sam Lee", "data_uri": "data:image/png;base64,AAAA"},
            "verified": {"display_name": "Quinn QA"}}, None)
        self.assertEqual(text, "Found by Sam Lee; verified by Quinn QA")

    def test_a_status_reads_as_a_word(self):
        from Tracker.reports.adapters.receiving_inspection_record import _structured_answer
        self.assertEqual(_structured_answer("status", {"status": "PASS"}, None), "Pass")
        self.assertEqual(_structured_answer("attestation", {"confirm": True}, None), "Confirmed")


class ReceivingRecordSourceTests(TenantTestCase):
    """R2: a split child printed "no inspection — dock-to-stock" though its source lot
    was inspected, and a held lot printed the same though it was waiting."""

    def _ctx(self, lot):
        from Tracker.reports.adapters.receiving_inspection_record import (
            build_receiving_inspection_record_context)
        lot.refresh_from_db()
        return build_receiving_inspection_record_context(lot, self.tenant_a)

    def test_a_piece_split_before_the_decision_carries_its_lots_inspection(self):
        from Tracker.services.mes.material_lot import split_material_lot
        parent = _lot(self.tenant_a, "L-R2", status="AWAITING_INSPECTION")
        child = split_material_lot(parent, Decimal(4))
        qr = QualityReports.objects.create(tenant=self.tenant_a, material_lot=parent,
                                           status="PASS", detected_by=self.user_a)
        ctx = self._ctx(child)
        self.assertEqual((ctx.report_number, ctx.inspected_as), (qr.report_number, "L-R2"))

    def test_a_piece_of_decided_stock_doesnt_take_a_later_inspection(self):
        from Tracker.services.mes.material_lot import split_material_lot
        parent = _lot(self.tenant_a, "L-R2S", status="ACCEPTED")
        child = split_material_lot(parent, Decimal(4))
        QualityReports.objects.create(tenant=self.tenant_a, material_lot=parent,
                                      status="PASS", detected_by=self.user_a)
        self.assertIsNone(self._ctx(child).report_number)

    def test_a_held_lot_with_no_inspection_says_why_it_waits(self):
        lot = _lot(self.tenant_a, "L-R2H", status="QUARANTINE", hold_reason="AWAITING_COC",
                   hold_reasons=["AWAITING_COC"])
        ctx = self._ctx(lot)
        self.assertIsNone(ctx.report_number)
        self.assertEqual(ctx.held_reasons, ["Awaiting CoC"])


class ReceivingPlanSnapshotTests(TenantTestCase):
    """R3: the record printed today's plan name and "receiving_aql" — not the standard,
    AQL and level the sample was drawn to."""

    def test_the_record_prints_the_plan_as_it_stood(self):
        from Tracker.reports.adapters.receiving_inspection_record import (
            build_receiving_inspection_record_context)
        from Tracker.models import Material
        seal = Material.objects.create(tenant=self.tenant_a, name="Seal", unit_of_measure="EA")
        step = Steps.objects.create(tenant=self.tenant_a, name="RIP - Seals", step_type="RECEIVING",
                                    material=seal)
        lot = _lot(self.tenant_a, "L-R3", status="ACCEPTED")
        QualityReports.objects.create(
            tenant=self.tenant_a, material_lot=lot, step=step, status="PASS",
            sampling_method="receiving_aql", sample_size=13, accept_number=1, reject_number=2,
            sampling_plan={"plan": "RIP - Seals", "standard": "ANSI/ASQ Z1.4", "aql": 1.0,
                           "inspection_level": "II", "severity": "TIGHTENED"})
        Steps.objects.filter(pk=step.pk).update(name="RIP - Seals (rev B)")  # tenant-safe: fixture, by pk
        ctx = build_receiving_inspection_record_context(lot, self.tenant_a)
        self.assertEqual((ctx.plan_name, ctx.strategy, ctx.aql, ctx.inspection_level, ctx.severity),
                         ("RIP - Seals", "ANSI/ASQ Z1.4", 1.0, "II", "TIGHTENED"))


class ReceivingPlanSnapshotKeptTests(SimpleTestCase):
    """R3: opening an inspection keeps the plan; plan_snapshot is the one builder (the
    outside-process return inspection keeps it too)."""

    def test_the_snapshot_names_the_standard_aql_and_level(self):
        from unittest import mock
        from Tracker.services.qms.acceptance_sampling import SamplePlan
        from Tracker.services.qms.receiving_inspection import plan_snapshot
        step = mock.Mock()
        step.name = "RIP - Seals"
        rs = mock.Mock(aql=Decimal("0.65"))
        with mock.patch("Tracker.services.qms.receiving_inspection.resolve_sampling_ruleset",
                        return_value=rs):
            snap = plan_snapshot(step, None, SamplePlan(20, 0, 1, "Z14", "II", "REDUCED"))
        self.assertEqual(snap, {"plan": "RIP - Seals", "standard": "ANSI/ASQ Z1.4", "aql": 0.65,
                                "inspection_level": "II", "severity": "REDUCED"})


# ---------------------------------------------------------------------------
# NCR — N1, N2; CAPA — C1, C2
# ---------------------------------------------------------------------------

class NcrReportTests(TenantTestCase):
    def _ctx(self, ncr):
        from Tracker.reports.adapters.ncr import NcrAdapter
        return NcrAdapter().build_context({"id": ncr.id}, self.user_a, self.tenant_a)

    def test_a_combined_ncr_names_the_one_it_went_into(self):
        """N1: a combined NCR printed "every decision has been carried out"."""
        lot = _lot(self.tenant_a, "L-N1")
        kept = make_disposition(tenant=self.tenant_a, material_lot=lot, description="A").ncr
        gone = make_disposition(tenant=self.tenant_a, material_lot=lot, description="B").ncr
        NCR.unscoped.filter(pk=gone.pk).update(combined_into=kept)  # tenant-safe: fixture, by pk
        self.assertEqual(self._ctx(gone).combined_into, kept.ncr_number)

    def test_a_lots_quantity_prints_in_its_own_unit(self):
        """N2: "40.0000 pcs", whatever the lot was counted in."""
        lot = _lot(self.tenant_a, "L-N2", quantity=Decimal(100), unit_of_measure="lb")
        d = make_disposition(tenant=self.tenant_a, material_lot=lot, quantity=Decimal("40.0000"),
                             description="Wrong alloy")
        [decision] = self._ctx(d.ncr).decisions
        self.assertEqual(decision.subject, "Lot L-N2 (40 lb)")


class CapaReportTests(TenantTestCase):
    def _ctx(self, capa):
        from Tracker.reports.adapters.capa_report import CapaReportAdapter
        return CapaReportAdapter().build_context({"id": capa.id}, self.user_a, self.tenant_a)

    def test_the_type_prints_the_models_label(self):
        """C1: the template's own label table had a phantom type and missed SUPPLIER."""
        capa = CAPA.objects.create(tenant=self.tenant_a, capa_type="SUPPLIER", severity="MINOR",
                                   problem_statement="Late certs", initiated_by=self.user_a)
        self.assertEqual(self._ctx(capa).capa_type_label, capa.get_capa_type_display())

    def test_a_rejected_plan_says_who_rejected_it_and_why(self):
        """C2: a rejected plan printed "approval is not required"."""
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import ApprovalRequest, ApprovalResponse
        capa = CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MAJOR",
                                   problem_statement="Bores oversize", initiated_by=self.user_a)
        req = ApprovalRequest.objects.create(
            tenant=self.tenant_a, approval_number="APR-C2", approval_type="CAPA_MAJOR",
            content_type=ContentType.objects.get_for_model(CAPA), object_id=str(capa.id))
        ApprovalResponse.objects.create(tenant=self.tenant_a, approval_request=req,
                                        approver=self.user_a, decision="REJECTED",
                                        comments="Containment missing")
        CAPA.objects.filter(pk=capa.pk).update(approval_status="REJECTED")  # tenant-safe: fixture, by pk
        capa.refresh_from_db()
        approval = self._ctx(capa).approval
        self.assertEqual((approval.rejected_by is not None, approval.rejection_note),
                         (True, "Containment missing"))


# ---------------------------------------------------------------------------
# Lot trace — L1; CoC ruling — CoC1..CoC3
# ---------------------------------------------------------------------------

class LotTraceShippedLotTests(_ShippingFixture):
    """L1: a lot shipped to a customer as a lot showed as never having left."""

    def test_a_lot_shipped_whole_is_on_its_trace(self):
        from Tracker.services.mes.lot_trace import trace_lot
        from Tracker.services.mes.shipping import ship
        lot = _lot(self.tenant, "L-L1", status="ACCEPTED")
        shipment = ship(tenant=self.tenant, user=self.user, customer=self.fleet,
                        lots=[{"lot": lot, "quantity": None}])
        trace = trace_lot(lot)
        self.assertEqual([(r["lot_number"], r["quantity"], r["shipment"], r["customer"])
                          for r in trace["shipped"]],
                         [("L-L1", 10.0, shipment.shipment_number, "Fleet Co")])
        self.assertEqual(trace["customers"], ["Fleet Co"])

    def test_a_piece_split_off_to_ship_is_on_its_lots_trace(self):
        from Tracker.services.mes.lot_trace import trace_lot
        from Tracker.services.mes.shipping import ship
        lot = _lot(self.tenant, "L-L1S", status="ACCEPTED")
        ship(tenant=self.tenant, user=self.user, customer=self.fleet,
             lots=[{"lot": lot, "quantity": Decimal(3)}])
        [row] = trace_lot(lot)["shipped"]
        self.assertEqual((row["lot_number"], row["quantity"]), ("L-L1S-01", 3.0))


class CocRulingTests(_ShippingFixture):
    """CoC ruling 2026-12-09: CoC1 certifies what we built or worked on; CoC2 our stock
    shipped as supplied, in its own section; CoC3 customer property goes back on the
    packing list only. The button and the CoC agree on one count."""

    def _ship(self, parts=(), lots=()):
        from Tracker.services.mes.shipping import ship
        return ship(tenant=self.tenant, user=self.user, customer=self.fleet, parts=list(parts),
                    lots=[{"lot": x, "quantity": None} for x in lots])

    def _docs(self, shipment):
        from Tracker.reports.adapters.shipment_documents import build_shipment_document_context
        return (build_shipment_document_context(shipment, self.tenant, self.user),
                build_shipment_document_context(shipment, self.tenant, self.user,
                                                certifiable_only=True))

    def _count(self, shipment):
        from Tracker.serializers.shipping import CustomerShipmentSerializer
        return CustomerShipmentSerializer(shipment).data["certifiable_items"]

    def test_coc1_units_are_certified_as_worked(self):
        shipment = self._ship(parts=[self._part("C1-1")])
        _, coc = self._docs(shipment)
        self.assertEqual(([i.serials for i in coc.items], coc.work_done, coc.supplied),
                         ([["C1-1"]], "manufactured", []))
        self.assertEqual(self._count(shipment), 1)

    def test_coc2_our_lot_is_certified_as_supplied(self):
        from Tracker.models import Companies
        acme = Companies.objects.create(tenant=self.tenant, name="Acme Seals", is_customer=False)
        lot = _lot(self.tenant, "L-C2", status="ACCEPTED", supplier=acme, heat_number="H-77",
                   supplier_lot_number="AC-9")
        shipment = self._ship(lots=[lot])
        packing, coc = self._docs(shipment)
        self.assertEqual(coc.items, [])
        [s] = coc.supplied
        self.assertEqual((s.lot, s.heat, s.supplier, s.supplier_lot, s.quantity, s.supplier_coc),
                         ("L-C2", "H-77", "Acme Seals", "AC-9", "10 EA", False))
        self.assertEqual([i.serials for i in packing.items], [["Lot L-C2"]])
        self.assertEqual(self._count(shipment), 1)

    def test_coc3_customer_property_is_on_the_packing_list_only(self):
        from rest_framework.exceptions import ValidationError
        from Tracker.reports.adapters.shipment_documents import ShipmentCocAdapter
        lot = _lot(self.tenant, "L-C3", status="ACCEPTED", owner=self.fleet)
        shipment = self._ship(lots=[lot])
        packing, coc = self._docs(shipment)
        self.assertEqual(([c.lot for c in packing.customer_property], packing.items),
                         (["L-C3"], []))
        self.assertEqual((coc.items, coc.supplied), ([], []))
        # Nothing to certify: the page doesn't offer the CoC, and the CoC refuses.
        self.assertEqual(self._count(shipment), 0)
        with self.assertRaises(ValidationError):
            ShipmentCocAdapter().build_context({"shipment_id": shipment.id}, self.user, self.tenant)

    def test_a_mixed_shipment_puts_each_in_its_section(self):
        ours = _lot(self.tenant, "L-MX1", status="ACCEPTED")
        theirs = _lot(self.tenant, "L-MX2", status="ACCEPTED", owner=self.fleet)
        shipment = self._ship(parts=[self._part("MX-1")], lots=[ours, theirs])
        packing, coc = self._docs(shipment)
        self.assertEqual(([i.serials for i in coc.items], [s.lot for s in coc.supplied]),
                         ([["MX-1"]], ["L-MX1"]))
        self.assertEqual([c.lot for c in packing.customer_property], ["L-MX2"])
        self.assertEqual(self._count(shipment), 2)


# ---------------------------------------------------------------------------
# The templates' new branches compile
# ---------------------------------------------------------------------------

class NewTemplateBranchesCompileTests(SimpleTestCase):
    def _ok(self, pdf):
        self.assertTrue(pdf.startswith(b"%PDF"))

    def test_coc_with_only_supplied_material(self):
        # authorized_by: the context model's default, which the raw fixture leaves out.
        self._ok(_render("shipment_coc.typ", "shipment_document_sample", items=[],
                         authorized_by=None, supplied=[{
            "item": "Bar stock", "lot": "L-1", "heat": "H-1", "quantity": "36 ft",
            "supplier": "Acme", "supplier_lot": "A-1", "source": "Manufacturer",
            "supplier_coc": True}]))

    def test_packing_list_with_customer_property(self):
        self._ok(_render("packing_list.typ", "shipment_document_sample", customer_property=[{
            "item": "Free-issue kit", "lot": "L-9", "quantity": "4 EA", "condition": "Accepted"}]))

    def test_receiving_record_held_and_split(self):
        self._ok(_render("receiving_inspection_record.typ", "receiving_inspection_record_sample",
                         report_number=None, held_reasons=["Awaiting CoC"]))
        self._ok(_render("receiving_inspection_record.typ", "receiving_inspection_record_sample",
                         inspected_as="L-PARENT", aql=0.65, inspection_level="II",
                         severity="TIGHTENED"))

    def test_ncr_combined(self):
        self._ok(_render("ncr_report.typ", "ncr_report_sample", combined_into="NCR-2026-000002",
                         state="CLOSED"))

    def test_capa_rejected_plan(self):
        data = json.loads((FIXTURES / "capa_report_sample.json").read_text(encoding="utf-8"))
        approval = {**data["approval"], "approval_required": True, "approval_status": "REJECTED",
                    "rejected_by": "Quinn QA", "rejected_at": "2026-12-09T15:00:00Z",
                    "rejection_note": "Containment missing"}
        self._ok(_render("capa_report.typ", "capa_report_sample", approval=approval,
                         capa_type_label="Supplier"))
