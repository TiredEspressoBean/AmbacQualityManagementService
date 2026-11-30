"""The escape and the customer returns — walked through the services (user go 2026-11-30).

1. ESCAPE LOAD, about three weeks ago: six Common Rail Injectors for Midwest Fleet on
   their own work order, built on Injector Build. They wash together in one load; the
   bath check reads in spec (the thermometer says ~60 °C) and they move on. Two ship to
   Midwest; the other four wait at the Ship step, the clerk's queue.
2. CALIBRATION FINDING, three days ago: the Wash Bath Thermometer fails its calibration,
   reading 8 °C low — the load really ran ~68 °C against the 65 °C limit. Maria raises
   one NCR by hand over all six (the calibration exposure's "Raise NCR…"): the four here
   held, each with a decision left open; the two shipped listed "Shipped on SHP-… to
   Midwest Fleet Services". The bath check's PASS stands as recorded; the NCR says why
   it was wrong. Containment is left unrecorded: it's the trainee's.
3. OPEN RETURN, yesterday: Midwest sends one of the two shipped units back. Luis
   (Receiving) receives it on Injector Reman, joining it to the escape's NCR. Left open,
   undecided.
4. CLOSED RETURN, earlier this week: an older Great Lakes unit came back (impact damage
   at installation; the customer wanted it back as received). QA decided Return to
   customer unrepaired, and Rosa sent it back — closed "Returned unrepaired", with its
   Returned As Received note.

Runs after the walks and before the wash-bath logger trace (which logs every finished
load, this one too — reading low, as the thermometer did).
"""
from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from Tracker.models import (
    BatchExecution, CalibrationRecord, CustomerReturn, CustomerShipment, EquipmentType,
    Equipments, NCR, Orders, OrdersStatus, Parts, Processes, ProcessStep, QualityReportEquipment,
    QualityReports, QuarantineDisposition, StepExecutionMeasurement,
)

from .qa_walk import DemoQaWalkSeeder

ESCAPE_ORDER = 'ORD-ESCAPE-01'
ESCAPE_WO = 'WO-ESCAPE-01'
ESCAPE_PARTS = [f'INJ-ESC-{i:03d}' for i in range(1, 7)]
CUSTOMER = 'Midwest Fleet Services'
BUILD = 'Injector Build'
REMAN = 'Injector Reman'
THERMOMETER = 'Wash Bath Thermometer TH-1'
CAL_CERT = 'CAL-TH1-2026-FAIL'
OPEN_RETURN_REF = 'MFS-RMA-2291'
CLOSED_RETURN_UNIT = 'INJ-0038-005'      # Great Lakes, shipped; nothing else relies on it
CLOSED_RETURN_REF = 'GLD-RET-0147'


class DemoEscapeSeeder(DemoQaWalkSeeder):
    """The escape load, its calibration finding and NCR, and two customer returns."""

    def seed(self, companies, users, manufacturing):  # noqa: D401 - overrides the walk's entry
        self.log("Seeding the escape load, its calibration finding and two customer returns...")
        result = {'order': None, 'work_order': None, 'parts': [], 'shipment': None,
                  'calibration': None, 'ncr': None, 'open_return': None, 'closed_return': None,
                  'override_count': 0}
        by_email = (users or {}).get('by_email', {})
        self.operator = by_email.get('ken.ops@demo.ambac.com')
        self.mike = by_email.get('mike.ops@demo.ambac.com')
        self.casey = by_email.get('casey.dual@demo.ambac.com')
        self.sarah = by_email.get('sarah.qa@demo.ambac.com')
        self.maria = by_email.get('maria.qa@demo.ambac.com')
        self.luis = by_email.get('luis.recv@demo.ambac.com')
        self.rosa = by_email.get('rosa.ship@demo.ambac.com')
        if not all((self.operator, self.mike, self.casey, self.sarah, self.maria, self.luis, self.rosa)):
            self.log("  Warning: an escape-exhibit user is missing; skipping.", warning=True)
            return result
        process = Processes.objects.filter(tenant=self.tenant, name=BUILD).order_by('-created_at').first()
        reman = Processes.objects.filter(tenant=self.tenant, name=REMAN).order_by('-created_at').first()
        customer = next((c for c in (companies or []) if c.name == CUSTOMER), None)
        if process is None or reman is None or customer is None:
            self.log("  Warning: a process or Midwest Fleet is missing; skipping.", warning=True)
            return result
        self.route = [ps.step for ps in
                      ProcessStep.objects.filter(process=process).select_related('step').order_by('order')]
        self.step = {s.name: s for s in self.route}
        part_type = self.route[0].part_type
        self.equipment = self._operational_equipment()
        thermometer = self._thermometer()

        # 1. The escape load: built, washed with the thermometer, two shipped, four queued.
        order = Orders.objects.update_or_create(
            tenant=self.tenant, order_number=ESCAPE_ORDER,
            defaults={'name': 'Midwest Fleet injectors (escape)', 'company': customer,
                      'order_status': OrdersStatus.IN_PROGRESS,
                      'estimated_completion': (self.today - timedelta(days=14)).date()})[0]
        with transaction.atomic():
            wo = self._work_order(order, process, ESCAPE_WO, len(ESCAPE_PARTS))
            parts = self._parts(wo, part_type, ESCAPE_PARTS)
            self._build_to_ship(wo, parts, thermometer, result)
        built_at = self.today - timedelta(days=19)
        self._space_out(wo, built_at)
        self._date_load(wo)
        with transaction.atomic():
            shipment = self._ship(parts[:2], days_ago=17)
        result.update(order=order, work_order=wo, parts=parts, shipment=shipment)

        # 2. The thermometer fails its calibration; Maria raises the NCR over the load.
        with transaction.atomic():
            calibration = self._fail_thermometer(thermometer, days_ago=3)
            ncr = self._raise_escape_ncr(parts, calibration, days_ago=3)
        result.update(calibration=calibration, ncr=ncr)

        # 3. One shipped unit comes back yesterday, onto the escape's NCR.
        with transaction.atomic():
            result['open_return'] = self._receive(
                parts[0], reman, days_ago=1, ncr=ncr, reference=OPEN_RETURN_REF,
                complaint="Injector sticking; carbon residue found on the nozzle.")

        # 4. An older unit came back and went back unrepaired.
        older = Parts.objects.filter(tenant=self.tenant, ERP_id=CLOSED_RETURN_UNIT,
                                     part_status='SHIPPED').first()
        if older is None:
            self.log(f"  Warning: {CLOSED_RETURN_UNIT} isn't shipped; no closed return.", warning=True)
        else:
            with transaction.atomic():
                result['closed_return'] = self._returned_unrepaired(older, reman)

        self._report(result)
        return result

    # ---- 1. the escape load --------------------------------------------------

    def _thermometer(self):
        """The instrument the Wash bath reading is taken with, in calibration until the
        finding: a passing calibration half a year ago."""
        eq_type, _ = EquipmentType.objects.get_or_create(
            tenant=self.tenant, name='Thermometer',
            defaults={'description': 'Process bath thermometers', 'requires_calibration': True,
                      'default_calibration_interval_days': 365})
        thermometer, _ = Equipments.objects.get_or_create(
            tenant=self.tenant, name=THERMOMETER,
            defaults={'serial_number': 'TH-1', 'equipment_type': eq_type})
        start = (self.today - timedelta(days=180)).date()
        CalibrationRecord.objects.update_or_create(
            tenant=self.tenant, equipment=thermometer, calibration_date=start,
            defaults={'due_date': start + timedelta(days=365),
                      'result': CalibrationRecord.CalibrationResult.PASS,
                      'calibration_type': CalibrationRecord.CalibrationType.SCHEDULED,
                      'performed_by': 'Demo Calibration Services',
                      'external_lab': 'Demo Calibration Services',
                      'certificate_number': 'CAL-TH1-2026-PASS',
                      'standards_used': 'NIST-traceable reference thermometer',
                      'as_found_in_tolerance': True, 'adjustments_made': False,
                      'notes': 'Within ±0.5 °C across 20–90 °C.'})
        return thermometer

    def _build_to_ship(self, wo, parts, thermometer, result):
        """Every step of the build on the services, up to the Ship step: first pieces
        bought off by Sarah, the plating out and back, the wash one load whose bath check
        is read with the thermometer — in spec, as it read."""
        for step in self.route:
            if step.name == 'Ship':
                break
            if step.name == 'Wash':
                production, self.equipment = self.equipment, thermometer
                self._run_batch_step(wo, parts, 'Wash', result)
                self.equipment = production
                self._link_thermometer(wo, thermometer)
                continue
            if step.name == 'Nitride Coating':
                self._nitride(parts)
                continue
            operator = self.mike if step.name in ('Assembly', 'Flow Calibration') else None
            if step.requires_first_piece_inspection:
                from Tracker.services.qms.first_piece import quantity
                firsts = parts[:quantity(step)]
                self._run_step_for(firsts, step.name, result, advance=False, operator=operator)
                self._buy_off(wo, step.name, firsts[0])
                for p in firsts:
                    self._advance(p, 'PASS' if step.is_decision_point else None, operator)
                rest = parts[len(firsts):]
            else:
                rest = parts
            self._run_step_for(rest, step.name, result, operator=operator)

    def _link_thermometer(self, wo, thermometer):
        """The load's bath reading was taken with the thermometer: on its record and its
        readings, so the calibration finding's exposure lists it."""
        load = BatchExecution.objects.filter(work_order=wo, step=self.step['Wash']).first()
        if load is None:
            return
        for report in QualityReports.objects.filter(batch_execution=load):
            QualityReportEquipment.objects.get_or_create(
                quality_report=report, equipment=thermometer, defaults={'role': 'GAUGE'})
        StepExecutionMeasurement.objects.filter(batch_execution=load).update(equipment=thermometer)

    def _date_load(self, wo):
        """The load, its readings and its record follow the parts' Wash visits (as the
        failed-load exhibit's are dated): loaded, sealed ten minutes later, run 30 min."""
        from Tracker.models import StepExecution, SubstepCompletion, SubstepResponse
        load = BatchExecution.objects.filter(work_order=wo, step=self.step['Wash']).first()
        if load is None:
            return
        start = (StepExecution.objects.filter(part__work_order=wo, step=load.step)
                 .exclude(started_at__isnull=True).order_by('started_at')
                 .values_list('started_at', flat=True).first())
        if start is None:
            return
        sealed, done = start + timedelta(minutes=10), start + timedelta(minutes=40)
        BatchExecution.objects.filter(pk=load.pk).update(started_at=start, sealed_at=sealed,
                                                         completed_at=done)
        StepExecutionMeasurement.objects.filter(batch_execution=load).update(recorded_at=done)
        SubstepResponse.objects.filter(batch_execution=load).update(responded_at=done)
        SubstepCompletion.objects.filter(batch_execution=load).update(completed_at=done)
        QualityReports.objects.filter(batch_execution=load).update(created_at=done, updated_at=done)

    def _ship(self, parts, *, days_ago):
        from Tracker.services.mes.shipping import ship
        shipment = ship(tenant=self.tenant, user=self.rosa, parts=parts, carrier='UPS Freight',
                        tracking_number='1Z-DEMO-ESC-0001', reference=ESCAPE_ORDER)
        CustomerShipment.objects.filter(pk=shipment.pk).update(
            shipped_at=self.today - timedelta(days=days_ago))
        shipment.refresh_from_db()
        return shipment

    # ---- 2. the calibration finding ----------------------------------------------

    def _fail_thermometer(self, thermometer, *, days_ago):
        from Tracker.services.mes.work_order import apply_calibration_result_to_equipment
        on = (self.today - timedelta(days=days_ago)).date()
        record, _ = CalibrationRecord.objects.update_or_create(
            tenant=self.tenant, equipment=thermometer, calibration_date=on,
            defaults={'due_date': on,
                      'result': CalibrationRecord.CalibrationResult.FAIL,
                      'calibration_type': CalibrationRecord.CalibrationType.SCHEDULED,
                      'performed_by': 'Demo Calibration Services',
                      'external_lab': 'Demo Calibration Services',
                      'certificate_number': CAL_CERT,
                      'standards_used': 'NIST-traceable reference thermometer',
                      'as_found_in_tolerance': False, 'adjustments_made': False,
                      'notes': 'Reads 8 °C low across 40–80 °C (as found 52.0 at a 60.0 '
                               'reference). Probe drifted; replaced.'})
        apply_calibration_result_to_equipment(record)
        return record

    def _raise_escape_ncr(self, parts, calibration, *, days_ago):
        """Maria raises one NCR over the load from the thermometer's exposure — the four
        still here held with a decision each, left open; the two shipped listed where
        they went. Containment is the trainee's."""
        from Tracker.services.qms.ncr import raise_ncr_for_parts
        load = BatchExecution.objects.filter(work_order=parts[0].work_order,
                                             step=self.step['Wash']).first()
        washed = (load.completed_at if load is not None else self.today).astimezone(
            timezone.get_current_timezone()).date()
        ncr = raise_ncr_for_parts(
            [Parts.objects.get(pk=p.pk) for p in parts], user=self.maria, severity='MAJOR',
            description=(f"{THERMOMETER} found reading 8 °C low at calibration ({CAL_CERT}); "
                         f"the Wash load of {washed:%Y-%m-%d} really ran ~68 °C against the "
                         f"65 °C limit. Two of its six units have shipped to {CUSTOMER}."))
        at = self.today - timedelta(days=days_ago, hours=-4)
        QualityReports.objects.filter(ncr=ncr).update(created_at=at, updated_at=at)
        QuarantineDisposition.objects.filter(ncr=ncr).update(created_at=at)
        NCR.objects.filter(pk=ncr.pk).update(created_at=at)
        ncr.refresh_from_db()
        return ncr

    # ---- 3 and 4. customer returns ---------------------------------------------

    def _receive(self, unit, process, *, days_ago, complaint, reference, ncr=None):
        from Tracker.services.qms.customer_return import receive_return
        unit = Parts.objects.get(pk=unit.pk)
        customer_return = receive_return(unit, user=self.luis, process=process,
                                         complaint=complaint, customer_reference=reference, ncr=ncr)
        at = self.today - timedelta(days=days_ago)
        CustomerReturn.objects.filter(pk=customer_return.pk).update(received_at=at)
        if customer_return.receipt_report_id:
            QualityReports.objects.filter(pk=customer_return.receipt_report_id).update(
                created_at=at, updated_at=at)
        QuarantineDisposition.objects.filter(part=customer_return.returned_part).update(created_at=at)
        if ncr is None:
            NCR.objects.filter(pk=customer_return.ncr_id).update(created_at=at)
        customer_return.refresh_from_db()
        return customer_return

    def _returned_unrepaired(self, unit, process):
        """Received, contained (Sarah), decided Return to customer unrepaired (Maria),
        sent back by Rosa — closed "Returned unrepaired"."""
        from Tracker.services.qms.customer_return import return_unrepaired
        from Tracker.services.qms.disposition import decide_disposition
        from Tracker.services.qms.ncr import record_containment
        customer_return = self._receive(
            unit, process, days_ago=5, reference=CLOSED_RETURN_REF,
            complaint="Impact damage to the inlet from installation; customer asked for it "
                      "back as received.")
        record_containment(customer_return.ncr, user=self.sarah, action=(
            'Unit tagged and held in the returns cage on receipt; no other units affected.'))
        decision = QuarantineDisposition.objects.get(part=customer_return.returned_part,
                                                     ncr=customer_return.ncr)
        decide_disposition(decision, disposition_type='RETURN_TO_CUSTOMER', authorized_by=self.maria,
                           notes='Inlet damage is installation impact, not a product fault; the '
                                 'customer declined repair and asked for it back as received.')
        shipment = return_unrepaired(customer_return, user=self.rosa, carrier='UPS Ground',
                                     tracking_number='1Z-DEMO-RET-0147', reference=CLOSED_RETURN_REF)
        sent = self.today - timedelta(days=3)
        CustomerShipment.objects.filter(pk=shipment.pk).update(shipped_at=sent)
        CustomerReturn.objects.filter(pk=customer_return.pk).update(closed_at=sent)
        NCR.objects.filter(pk=customer_return.ncr_id, containment_completed_at__isnull=False).update(
            containment_completed_at=self.today - timedelta(days=5, hours=-1))
        QuarantineDisposition.objects.filter(pk=decision.pk).update(
            decision_authorized_at=self.today - timedelta(days=4))
        customer_return.refresh_from_db()
        return customer_return

    def _report(self, result):
        ncr, shipment = result.get('ncr'), result.get('shipment')
        self.log(f"  {ESCAPE_WO} ({ESCAPE_ORDER}): {', '.join(ESCAPE_PARTS)}; "
                 f"{ESCAPE_PARTS[0]} and {ESCAPE_PARTS[1]} shipped on "
                 f"{shipment.shipment_number if shipment else '—'}")
        self.log(f"  {THERMOMETER} failed calibration {CAL_CERT}; "
                 f"{ncr.ncr_number if ncr else 'no NCR'} raised by Maria over the load")
        for key in ('open_return', 'closed_return'):
            r = result.get(key)
            if r is not None:
                self.log(f"  {r.return_number}: {r.original_part.ERP_id}, {r.status}"
                         f"{' — ' + r.get_outcome_display() if r.outcome else ''}")
