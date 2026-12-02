"""
Demo scenario orchestrator.

Coordinates all demo seeders to create the interconnected story from DEMO_DATA_SYSTEM.md.
This is the main entry point for demo mode seeding.

The demo scenario creates:
1. Foundation: Users, companies
2. Manufacturing: Processes, steps, equipment
3. Orders: Three orders showing different states (pending, in-progress, completed)
4. Quality events: Failures, dispositions, SPC data
5. CAPAs: Linked to quality failures
6. Training records: Including expired certifications
7. Documents: Work instructions, approvals

All data is deterministic and interconnected to support demo narratives.
"""

from django.utils import timezone
from datetime import timedelta

from Tracker.models import Tenant, PartTypes, Processes

from ..base import BaseSeeder
from .users import DemoUserSeeder
from .company import DemoCompanySeeder
from .manufacturing import DemoManufacturingSeeder
from .orders import DemoOrdersSeeder
from .quality import DemoQualitySeeder
from .capa import DemoCapaSeeder
from .training_records import DemoTrainingRecordsSeeder
from .documents import DemoDocumentsSeeder
from .training_exercises import TrainingExercisesSeeder
from .sampling import DemoSamplingSeeder
from .receiving import DemoReceivingSeeder
from .supplier_quality import DemoSupplierQualitySeeder
from .outside_process import DemoOutsideProcessSeeder
from .scheduling import DemoSchedulingSeeder
from .qa_walk import DemoQaWalkSeeder
from .ops_walk import DemoOpsWalkSeeder
from .planning import DemoPlanningSeeder
from .reman import DemoRemanSeeder
from .life_tracking import DemoLifeTrackingSeeder
from .models_3d import DemoThreeDModelSeeder
from .dwi import DemoDwiSeeder
from .dark_exhibits import DemoDarkExhibitSeeder
from .showcase import DemoShowcaseSeeder


class DemoScenario(BaseSeeder):
    """
    Main orchestrator for demo data seeding.

    Creates the full interconnected demo story with deterministic data
    that supports sales demos and training exercises.
    """

    def __init__(self, stdout, style, tenant=None, scale='small'):
        super().__init__(stdout, style, scale=scale)
        self.tenant = tenant
        self._verbose = False

        # Reference point for relative dates (e.g., "-7 days")
        self.today = timezone.now().date()

    def seed(self):
        """
        Execute the full demo scenario.

        Returns:
            dict with all created data organized by category
        """
        self.log("=" * 60)
        self.log("DEMO SCENARIO: Creating deterministic demo data")
        self.log("=" * 60)

        result = {
            'tenant': self.tenant,
            'users': {},
            'companies': {},
            'orders': [],
            'quality_reports': [],
            'capas': [],
        }

        # Phase 1: Foundation
        self.log("\n--- Phase 1: Foundation (Users, Companies) ---")
        result['companies'] = self._seed_companies()
        result['users'] = self._seed_users(result['companies'])

        # Phase 2: Manufacturing Setup
        self.log("\n--- Phase 2: Manufacturing Setup ---")
        result['manufacturing'] = self._seed_manufacturing(result['users'])

        # Phase 2b: Sampling Rules
        self.log("\n--- Phase 2b: Sampling Rules ---")
        result['sampling'] = self._seed_sampling(result['manufacturing'])

        # Phase 2b2: Receiving Inspection (purchased material)
        self.log("\n--- Phase 2b2: Receiving Inspection ---")
        result['receiving'] = self._seed_receiving(
            result['companies'], result['users'], result['manufacturing'])

        # Phase 2b3: Supplier Quality (ASL, part approvals, CoC, holds)
        self.log("\n--- Phase 2b3: Supplier Quality ---")
        result['supplier_quality'] = self._seed_supplier_quality(
            result['companies'], result['users'], result['manufacturing'], result['receiving'])

        # Phase 2c: Reman Setup
        self.log("\n--- Phase 2c: Remanufacturing Setup ---")
        result['reman'] = self._seed_reman(result['companies'], result['users'], result['manufacturing'])

        # Phase 2d: Life Tracking
        self.log("\n--- Phase 2d: Life Tracking ---")
        result['life_tracking'] = self._seed_life_tracking(result['manufacturing'], result['reman'])

        # Phase 3: Orders (The Story)
        self.log("\n--- Phase 3: Orders and Work Orders ---")
        result['orders'] = self._seed_orders(result['companies'], result['users'], result['manufacturing'])

        # Phase 3b: Outside Processing (subcontract shipments — needs parts from orders)
        self.log("\n--- Phase 3b: Outside Processing ---")
        result['outside_process'] = self._seed_outside_process(
            result['companies'], result['users'], result['manufacturing'], result['orders'])

        # Phase 3c: WorkCenters — runs AFTER all step-creating seeders so it can
        # back-fill Step.work_center by (step_type, is_outside_process).
        self.log("\n--- Phase 3c: Work Centers ---")
        result['work_centers'] = self._seed_work_centers()

        # Phase 3d: Scheduler inputs — affinities/timings/shift/rostering so a solve
        # produces a real machine schedule. Needs steps + equipment (all above).
        self.log("\n--- Phase 3d: Scheduler Inputs ---")
        result['scheduling'] = self._seed_scheduling()

        # Phase 3e: Labor time entries — a prior work week of clock history for
        # floor staff, so the Operator Hours (payroll) screen has data. Needs
        # work-centers (3c, primary stations) + live WOs (3).
        self.log("\n--- Phase 3e: Labor Time Entries ---")
        result['time_entries'] = self._seed_time_entries()

        # Phase 3f: Calendar events — closures, labor blocks, and an overtime
        # window, anchored to "today" so they sit inside the solve horizon.
        self.log("\n--- Phase 3f: Calendar Events ---")
        result['calendar'] = self._seed_calendar_events()

        # Phase 4: Quality Events
        self.log("\n--- Phase 4: Quality Events ---")
        result['quality'] = self._seed_quality_events(result['orders'], result['users'], result['manufacturing'])

        # Phase 4b: 3D Models and Annotations
        self.log("\n--- Phase 4b: 3D Models and Annotations ---")
        result['models_3d'] = self._seed_3d_models(result['users'])

        # Phase 4c: DWI work instructions (substeps + 3D callouts) — authored across
        # the process plus the receiving + OSP steps for the new completion adapters.
        self.log("\n--- Phase 4c: DWI Work Instructions ---")
        result['dwi'] = self._seed_dwi(
            result['manufacturing'], result['models_3d'],
            result['receiving'], result['outside_process'])

        # Phase 4c2: Batch cycle readings — backfill bath-temp captures onto the
        # sealed Cleaning loads now that the wash inspection substep exists (4c).
        # Gives the part traveler real cycle data to surface without a live run.
        self.log("\n--- Phase 4c2: Batch Cycle Readings ---")
        self._backfill_batch_captures(result['users'])

        # Phase 4c3: this morning's plan and how the floor ran against it (Planner
        # track module 9). Before any other phase releases work, so the morning plan
        # holds only its own five jobs and isn't charged with the rest of the shop;
        # after 4c, whose Machining substeps the walk captures on.
        self.log("\n--- Phase 4c3: The Planner's Morning ---")
        from .plan_walk import DemoPlanWalkSeeder
        plan_walk = DemoPlanWalkSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        result['plan_walk'] = plan_walk.seed(None, result['users'])

        # Phase 4d: SHOWCASE storyline (named objects threaded by one hero part)
        self.log("\n--- Phase 4d: Showcase Storyline ---")
        result['showcase'] = self._seed_showcase(
            result['manufacturing'], result['models_3d'], result['users']
        )

        # Phase 4d2: torn-down cores leave teardown (stock / rebuild). After showcase,
        # which releases the assembly BOM a rebuild scope is resolved from.
        self._release_walked_cores(result['users'])

        # Phase 5: CAPAs
        self.log("\n--- Phase 5: CAPAs ---")
        result['capas'] = self._seed_capas(result['users'])

        # Phase 6: Training Records
        self.log("\n--- Phase 6: Training Records ---")
        result['training'] = self._seed_training(result['users'])

        # Phase 6b: QA Inspector exhibits, walked through the services. After the
        # training records, so the training gate has requirements to refuse on (Mike's
        # start at Nozzle Inspection is authorised by Casey for real); needs the DWI
        # substeps from Phase 4c.
        self.log("\n--- Phase 6b: QA Inspector Exhibits ---")
        result['qa_walk'] = self._seed_qa_walk(
            result['companies'], result['users'], result['manufacturing'])

        self.log("\n--- Phase 6c: Operator Exhibits ---")
        result['ops_walk'] = self._seed_ops_walk(
            result['companies'], result['users'], result['manufacturing'])

        self.log("\n--- Phase 6d: Block on Out-of-Spec Exhibit ---")
        result['oos_block'] = self._seed_oos_block(result['companies'], result['users'])

        # Phase 6d1: the escape load (a thermometer found reading low after the load
        # shipped), its hand-raised NCR, and two customer returns. After the walks and the
        # batch backfill (so the load isn't re-captured, nor picked as the hot load),
        # before the wash-bath logger trace (which logs this load too).
        self.log("\n--- Phase 6d1: Escape Load and Customer Returns ---")
        from .escape import DemoEscapeSeeder
        escape = DemoEscapeSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        escape._verbose = self._verbose
        companies = result['companies']
        result['escape'] = escape.seed(
            companies.get('customers', []) if isinstance(companies, dict) else [],
            result['users'], result['manufacturing'])

        # Phase 6d2: the wash tank's logger trace through every finished load, and the
        # CAPA QA raised from its out-of-control point on the SPC page. After the walks,
        # whose finished Wash loads it logs too (enough readings for 20+ subgroups at
        # every subgroup size the SPC page offers).
        self.log("\n--- Phase 6d2: Wash Bath Logger and SPC CAPA ---")
        result['bath_log'] = DemoOrdersSeeder(
            self.stdout, self.style, self.tenant, scale=self.scale).log_bath_temperature_trace()
        result['spc_capa'] = DemoCapaSeeder(
            self.stdout, self.style, self.tenant, scale=self.scale).seed_spc_capa(result['users'])

        # Each NCR's CAPA call, as QA makes it: the seeded CAPAs link the NCRs they answer
        # (CAPA raised), and a closed one-off is recorded as needing none — leaving the
        # open ones for the "Awaiting CAPA decision" list.
        # One open NCR the product raised from a cosmetic finding: its record has only a
        # MINOR defect, so the NCR reads Minor (an undecided NCR follows its worst defect).
        self.log("\n--- Phase 6d2b: A Minor finding ---")
        result['minor_ncr'] = self._seed_minor_finding(result['users'])
        # An NCR the product raised is as old as the failure that raised it. The seed
        # backdates records after the fact, so the NCRs follow them (aging has data).
        result['ncr_dates'] = self._date_ncrs_by_their_records()
        # Finished units waiting to ship go on the Finished Goods shelves, by recorded
        # moves (storage_layout).
        result['finished_shelved'] = self._shelve_finished_units(result['users'])
        # The seed assigns decisions in bulk (no save signal): their NCRs follow, as a
        # decision taken in the product takes its unowned NCR.
        result['ncr_owners'] = self._adopt_ncr_owners()

        self.log("\n--- Phase 6d3: CAPA calls on NCRs ---")
        result['capa_calls'] = self._decide_capa_calls(result['users'])

        # The demand outlook exhibit for the Planner, Production Manager, Purchasing
        # and Shipping tracks: a two-year forecast from this month, a tentative (RFI)
        # deal and an overdue order line. See seed/demo/forecast.py.
        self.log("\n--- Phase 6e: Demand Outlook ---")
        from .forecast import DemoForecastSeeder
        fc = DemoForecastSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        fc._verbose = self._verbose
        result['forecast'] = fc.seed(result['companies'].get('customers', [])
                                     if isinstance(result['companies'], dict) else [])

        # Phase 7: Documents and Approvals
        self.log("\n--- Phase 7: Documents and Approvals ---")
        result['documents'] = self._seed_documents(result['users'])

        # After the documents phase: the starter DOCUMENT_RELEASE template must exist
        # first, so the drawing template doesn't become the type's default.
        self.log("\n--- Phase 7b: Sequential Approval in Stages ---")
        from .sequential_approval import DemoSequentialApprovalSeeder
        seq = DemoSequentialApprovalSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seq._verbose = self._verbose
        result['sequential_approval'] = seq.seed(result['users'])

        # Phase 8: Training Exercise Data (TRAIN-* objects)
        self.log("\n--- Phase 8: Training Exercise Data ---")
        result['training_exercises'] = self._seed_training_exercises(
            result['companies'],
            result['users'],
            result['manufacturing']
        )

        # Phase 9: light the exhibits that are built but have nothing to show.
        # Runs here because every block depends on orders, work orders, parts, lots,
        # BOMs and step executions already existing — order lines are derived from
        # work orders, and consumption draws against steps a part has actually run.
        self.log("\n--- Phase 9: Dark Exhibits ---")
        result['dark_exhibits'] = self._seed_dark_exhibits(result['users'])

        # Last, deliberately: it attaches an out-of-cal gauge to each inspector's
        # most recent quality report, and reports are still being written by
        # showcase, qa_walk and the training exercises above. Run it inside the
        # quality seeder (which is called much earlier) and only the QA Manager
        # has filed anything yet, so the nag lands on the wrong home page.
        nagged = self._link_gauge_nag()
        self.log(f"\nLinked {nagged} inspector gauge(s) for the home calibration nag")

        # Same reason to run last: it links a gauge to the reports already filed.
        exposed = self._seed_found_out_calibration()
        self.log(f"Found a gauge out at calibration — {exposed} report(s) in its exposure window")

        # Last of all: it releases what the seeders above made and solves over it.
        self.log("\n--- Phase 10: The Plan (releases, new order, downtime, solve) ---")
        planner = DemoPlanningSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        planner._verbose = self._verbose
        result['planning'] = planner.seed(result['users'])

        # After every walk: Assembly's "used?" question on the optional seal kit is
        # required, so a walk that completes Assembly after it would have to answer it.
        self.log("\n--- Phase 10b: Optional part used? ---")
        from .optional_part import DemoOptionalPartSeeder
        optional = DemoOptionalPartSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        optional._verbose = self._verbose
        result['optional_part'] = optional.seed(result['users'])

        # After every order exists: a customer sees only orders naming them (or
        # inviting them), so each company's portal contact is named on its orders.
        named = self._name_portal_customers(result['users'])
        self.log(f"Named the portal contact on {named} customer order(s)")

        self.log("\n" + "=" * 60)
        self.log("DEMO SCENARIO: Complete")
        self.log("=" * 60)

        return result

    def _decide_capa_calls(self, users):
        """Link each seeded CAPA to the NCRs it answers — its reports' NCRs, and for the
        bath-temperature CAPA the hot Wash load's — which marks them CAPA raised; then
        record No CAPA needed, with the reason, on every closed NCR still undecided."""
        from Tracker.models import CAPA, NCR
        from Tracker.services.qms.capa_decision import record_decision, stamp_promoted
        qa = users.get('qa_manager') or (users.get('qa_staff') or [None])[0]
        promoted = 0
        bath = CAPA.objects.filter(tenant=self.tenant, capa_number='CAPA-2024-006').first()
        hot = (NCR.objects.filter(tenant=self.tenant, batch_execution__isnull=False,
                                  step__name='Wash', state='CLOSED').order_by('created_at').first())
        if bath is not None and hot is not None:
            # The NCR and the cycle's inspection record it answers.
            bath.ncrs.add(hot)
            bath.quality_reports.add(*hot.reports.all())
        for capa in CAPA.objects.filter(tenant=self.tenant):
            promoted += stamp_promoted(capa, qa)
        declined = 0
        for ncr in NCR.objects.filter(tenant=self.tenant, state='CLOSED', capa_decision__isnull=True):
            record_decision(ncr, decision='NOT_REQUIRED', user=qa,
                            note="One-off: the disposition covered it; no systemic cause found.")
            declined += 1
        waiting = NCR.objects.filter(tenant=self.tenant, capa_decision__isnull=True,
                                     combined_into__isnull=True).count()
        self.log(f"  {promoted} NCR(s) CAPA raised, {declined} closed one-off(s) need none, "
                 f"{waiting} awaiting a decision")
        return {'promoted': promoted, 'declined': declined, 'waiting': waiting}

    def _seed_minor_finding(self, users):
        """INJ-0042-020 at Assembly: tool marks on the turned body, recorded as a MINOR
        defect. The failure raises its NCR at the MAJOR default; the defect brings it down."""
        from Tracker.models import NCR, Parts, QualityErrorsList, QualityReportDefect, QualityReports
        from Tracker.services.qms.ncr import refresh_description
        part = Parts.objects.filter(tenant=self.tenant, ERP_id='INJ-0042-020').select_related('step').first()
        marks = QualityErrorsList.objects.filter(tenant=self.tenant, error_name='Tool marks').first()
        who = (users.get('operators') or users.get('employees') or [None])[0]
        if part is None or part.step_id is None or marks is None or who is None:
            return None
        report, _ = QualityReports.objects.get_or_create(
            tenant=self.tenant, report_number='QR-0042-020-AS',
            defaults={'part': part, 'step': part.step, 'status': 'FAIL', 'detected_by': who,
                      'description': 'Light tool marks on the turned body diameter - cosmetic, '
                                     'within the functional envelope'})
        QualityReportDefect.objects.get_or_create(
            report=report, error_type=marks, defaults={'count': 1, 'severity': 'MINOR'})
        # Found a week and a half ago, still waiting: the aged-NCR exhibit too.
        from datetime import timedelta
        from django.utils import timezone
        QualityReports.objects.filter(pk=report.pk).update(created_at=timezone.now() - timedelta(days=11))
        report.refresh_from_db()
        if not report.ncr_id:
            return None
        ncr = NCR.objects.get(pk=report.ncr_id)
        refresh_description(ncr)
        # A cosmetic one-off: QA calls it straight away. Still open, so it ages.
        from Tracker.services.qms.capa_decision import record_decision
        qa = users.get('qa_manager') or (users.get('qa_staff') or [None])[0]
        if qa is not None:
            record_decision(ncr, decision='NOT_REQUIRED', user=qa,
                            note="Cosmetic, within the functional envelope; no systemic cause.")
        self.log(f"  {ncr.ncr_number} over INJ-0042-020 reads Minor")
        return ncr.ncr_number

    def _shelve_finished_units(self, users):
        from Tracker.models import User
        from .storage_layout import shelve_finished_units
        clerk = (User.objects.filter(tenant=self.tenant, email='rosa.ship@demo.ambac.com').first()
                 or (users.get('managers') or [None])[0])
        moved = shelve_finished_units(self.tenant, clerk)
        self.log(f"  {moved} finished unit(s) on the Finished Goods shelves")
        return moved

    def _adopt_ncr_owners(self):
        from Tracker.models import NCR
        from Tracker.services.qms.ncr import adopt_owner
        before = NCR.objects.filter(tenant=self.tenant, assigned_to__isnull=False).count()
        for ncr in NCR.objects.filter(tenant=self.tenant, state='OPEN', assigned_to__isnull=True):
            adopt_owner(ncr)
        owned = NCR.objects.filter(tenant=self.tenant, assigned_to__isnull=False).count() - before
        self.log(f"  {owned} NCR(s) owned by whoever holds their decisions")
        return owned

    def _date_ncrs_by_their_records(self):
        """Each NCR the product raised from a failure, dated at its earliest record, never later
        than it was. A person's NCR (header by hand) keeps its own date."""
        from django.db.models import Min
        from Tracker.models import NCR
        moved = 0
        for ncr in (NCR.objects.filter(tenant=self.tenant, header_by_hand=False)
                    .annotate(first=Min('reports__created_at'))):
            if ncr.first is not None and ncr.first < ncr.created_at:
                NCR.objects.filter(pk=ncr.pk).update(created_at=ncr.first)
                moved += 1
        self.log(f"  {moved} NCR(s) dated at the record that raised them")
        return moved

    def _name_portal_customers(self, users):
        from Tracker.models import Orders
        named = 0
        for user in (users or {}).get('customers', []):
            if user.parent_company_id:
                named += Orders.objects.filter(
                    company_id=user.parent_company_id, customer__isnull=True).update(customer=user)
        return named

    def _seed_dark_exhibits(self, users):
        """Populate the surfaces the role audit found built-but-empty."""
        seeder = DemoDarkExhibitSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.seed(users)

    def _link_gauge_nag(self):
        """Give every inspector an out-of-cal gauge on their home page."""
        seeder = DemoQualitySeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.link_inspector_gauge()

    def _seed_found_out_calibration(self):
        """A gauge found out of tolerance and adjusted, so calibration exposure has a list."""
        seeder = DemoQualitySeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.seed_found_out_calibration()

    def _seed_companies(self):
        """Create demo companies."""
        seeder = DemoCompanySeeder(self.stdout, self.style, self.tenant)
        seeder._verbose = self._verbose
        return seeder.seed()

    def _seed_users(self, companies):
        """Create demo users and link to companies."""
        seeder = DemoUserSeeder(self.stdout, self.style, self.tenant)
        seeder._verbose = self._verbose
        return seeder.seed(companies=companies.get('by_name', {}))

    def _seed_manufacturing(self, users):
        """
        Create demo manufacturing setup with deterministic data.

        Creates:
        - Part types: Common Rail Injector
        - Process: Injector Reman with 11 steps including rework loop
        - Equipment: Flow test stands, torque wrenches with calibration
        - Measurement definitions for SPC
        """
        seeder = DemoManufacturingSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        return seeder.seed(users)

    def _seed_sampling(self, manufacturing):
        """
        Create demo sampling rules.

        Creates:
        - Standard and Enhanced inspection rulesets
        - Sampling rules linked to inspection steps
        """
        part_types = manufacturing.get('part_types', [])
        processes = manufacturing.get('processes', [])
        process = processes[0] if processes else Processes.objects.filter(tenant=self.tenant).first()

        seeder = DemoSamplingSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        return seeder.seed(part_types, process)

    def _seed_receiving(self, companies, users, manufacturing):
        """Create demo receiving inspection data (RIP + MaterialLots across the lifecycle)."""
        seeder = DemoReceivingSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.seed(companies, users, manufacturing)

    def _seed_supplier_quality(self, companies, users, manufacturing, receiving):
        """Seed the SQM surfaces: ASL qualifications across the lifecycle, part
        approvals (PPAP/FAI), CoC files on accepted lots, and a qualification hold."""
        seeder = DemoSupplierQualitySeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.seed(companies, users, manufacturing, receiving)

    def _seed_outside_process(self, companies, users, manufacturing, orders):
        """Seed OSP: an outside-process step + parts staged ready-to-ship, at vendor
        (SENT), and returned (RETURNED, return inspection open)."""
        seeder = DemoOutsideProcessSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.seed(companies, users, manufacturing, orders)

    def _seed_qa_walk(self, companies, users, manufacturing):
        """QA Inspector exhibits on WO-QA-INSPECT-01 (today) and -02 (yesterday),
        walked through the services. See seed/demo/qa_walk.py."""
        seeder = DemoQaWalkSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        company_list = companies.get('customers', []) if isinstance(companies, dict) else []
        return seeder.seed(company_list, users, manufacturing)

    def _seed_ops_walk(self, companies, users, manufacturing):
        """Operator exhibits on WO-OPS-01..03 and shift notes. See seed/demo/ops_walk.py."""
        seeder = DemoOpsWalkSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        company_list = companies.get('customers', []) if isinstance(companies, dict) else []
        return seeder.seed(company_list, users, manufacturing)

    def _seed_oos_block(self, companies, users):
        """A part held by Block on out-of-spec measurement, on a route of its own
        (WO-QA-OOS-01). See seed/demo/oos_block.py."""
        from .oos_block import DemoOutOfSpecBlockSeeder
        seeder = DemoOutOfSpecBlockSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        company_list = companies.get('customers', []) if isinstance(companies, dict) else []
        return seeder.seed(company_list, users, None)

    def _seed_calendar_events(self):
        """Seed plant closures, labor blocks, and an overtime window so the
        scheduling calendar (and the solver's working windows) have real data."""
        from .calendar_events import DemoCalendarSeeder
        seeder = DemoCalendarSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.seed()

    def _seed_time_entries(self):
        """Seed a prior work week of SHIFT/LUNCH/PRODUCTION clock entries for
        shop-floor users, feeding the Operator Hours / labor report."""
        from .time_entries import DemoTimeEntrySeeder
        seeder = DemoTimeEntrySeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.seed()

    def _seed_work_centers(self):
        """Seed the station-level demo work-centers (Teardown Bay, Wash Line,
        Test Cell, ...), map Step.work_center by step name (kind-heuristic
        fallback), place equipment, and create User↔WC memberships.
        See Documents/WORK_CENTER_DESIGN.md."""
        from .work_centers import DemoWorkCenterSeeder
        seeder = DemoWorkCenterSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.seed()

    def _seed_scheduling(self):
        """Seed the CP-SAT scheduler's inputs (affinities/timings/shift/rostering)."""
        seeder = DemoSchedulingSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.seed()

    def _seed_reman(self, companies, users, manufacturing):
        """
        Create demo remanufacturing data.

        Creates:
        - DisassemblyBOMLines for component definitions
        - Cores with various statuses
        - HarvestedComponents with grades
        """
        part_types = manufacturing.get('part_types', [])
        seeder = DemoRemanSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        return seeder.seed(companies, users, part_types)

    def _seed_life_tracking(self, manufacturing, reman):
        """
        Create demo life tracking data.

        Creates:
        - LifeLimitDefinitions (hours, cycles, shelf life)
        - PartTypeLifeLimit associations
        - LifeTracking records on cores and parts
        """
        part_types = manufacturing.get('part_types', [])
        cores = reman.get('cores', []) if reman else []

        seeder = DemoLifeTrackingSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        return seeder.seed(part_types, cores)

    def _seed_3d_models(self, users):
        """
        Create demo 3D models and heatmap annotations.

        Creates:
        - ThreeDModel records for part types
        - HeatMapAnnotations with defect positions
        """
        seeder = DemoThreeDModelSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        return seeder.seed(users)

    def _seed_dwi(self, manufacturing, models_3d, receiving=None, outside_process=None):
        """
        Author digital work instructions (Substep.body_blocks) across the demo
        steps: 3D part callouts + defect annotation on inspection steps,
        measurement captures wired to the demo MeasurementDefinitions,
        attestation/signature gates, and scan/photo captures — plus the receiving
        and OSP steps so the RECEIVING_COMPLETION / OSP_COMPLETION adapters demo.
        """
        seeder = DemoDwiSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        return seeder.seed(manufacturing, models_3d, receiving, outside_process)

    def _seed_showcase(self, manufacturing, models_3d, users):
        """
        Create the named SHOWCASE storyline objects for the guided demo:
        a DRAFT authoring clone of Injector Reman, a one-part work order, the
        hero part INJ-SHOWCASE-001 parked at Nozzle Inspection with an open
        StepExecution, and a FAIL quality report wired to a 3D-annotation
        error type. All tagged SHOWCASE and threaded by the hero part.
        """
        seeder = DemoShowcaseSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.seed(manufacturing, models_3d, users)

    def _seed_orders(self, companies, users, manufacturing):
        """
        Create demo orders with deterministic data.

        Creates:
        - ORD-2024-0042 (Midwest Fleet) - In progress, 24 parts at various stages
        - ORD-2024-0038 (Great Lakes) - Completed, triggered CAPA investigation
        - ORD-2024-0048 (Northern Trucking) - Pending, just received
        - Workflow execution data (StepExecution, StepTransitionLog)
        """
        # Get company list from result
        company_list = companies.get('customers', [])

        # Get part types and process
        part_types = manufacturing.get('part_types', [])
        processes = manufacturing.get('processes', [])
        process = processes[0] if processes else Processes.objects.filter(tenant=self.tenant).first()
        equipment = manufacturing.get('equipment', [])

        seeder = DemoOrdersSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        result = seeder.seed(company_list, users, part_types, process, equipment,
                             build_process=manufacturing.get('build_process'))

        # Seed workflow execution data for created parts
        workflow_result = seeder.seed_workflow_execution(process, users, equipment)
        result['workflow_execution'] = workflow_result

        # Seed FPI records for work orders
        seeder.seed_fpi_records(result['work_orders'], part_types, users, equipment)

        # Seed batch-execution history at the Cleaning batch step
        seeder.seed_batch_executions(process, users)

        # Last: shipping completes each unit's Ship step, so its history must exist.
        result['shipments'] = seeder.seed_shipments(users)

        return result

    def _release_walked_cores(self, users):
        seeder = DemoRemanSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        seeder._verbose = self._verbose
        return seeder.release_walked_cores(users)

    def _backfill_batch_captures(self, users):
        """Phase 4c2: seed bath-temp readings on the sealed Cleaning loads.

        Separate from _seed_orders because it must run after the DWI phase
        (4c) — the wash inspection substep the captures bind to is authored
        there. Re-instantiates the orders seeder; it queries the batches and
        substep it needs from the DB.
        """
        seeder = DemoOrdersSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        return seeder.backfill_batch_cycle_captures(users)

    def _seed_quality_events(self, orders, users, manufacturing):
        """
        Create demo quality events with deterministic data.

        Creates:
        - Quality reports for parts that failed inspection
        - Dispositions in various states (REWORK approved, pending)
        - SPC measurement data with Rule 2 violation pattern
        """
        seeder = DemoQualitySeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        result = seeder.seed(orders, users)

        # Also seed SPC data and baselines
        measurement_defs = manufacturing.get('measurement_definitions', [])
        if measurement_defs and result.get('quality_reports'):
            seeder.seed_spc_data(measurement_defs, result['quality_reports'], users)

        # Seed SPC baselines (frozen control limits)
        seeder.seed_spc_baselines(users)

        return result

    def _seed_capas(self, users):
        """
        Create demo CAPAs with deterministic data.

        Creates:
        - CAPA-2024-001: Closed with verification (torque wrench calibration)
        - CAPA-2024-003: In progress (nozzle defects, main demo)
        - CAPA-2024-005: Open, just initiated (customer complaint)
        """
        seeder = DemoCapaSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        return seeder.seed(users)

    def _seed_training(self, users):
        """
        Create demo training records with deterministic data.

        Creates:
        - Mike Rodriguez: NOZ-CERT expiring in 7 days
        - Dave Wilson: FLOW-CERT expired 15 days ago (blocking)
        - Other users: Current certifications
        """
        seeder = DemoTrainingRecordsSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        return seeder.seed(users)

    def _seed_documents(self, users):
        """
        Create demo documents with deterministic data.

        Creates:
        - WI-1001: Injector Disassembly (released)
        - WI-1002: Nozzle Inspection (released, updated per CAPA)
        - WI-1003: Flow Test Procedure (pending approval)
        """
        seeder = DemoDocumentsSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        return seeder.seed(users)

    def _seed_training_exercises(self, companies, users, manufacturing):
        """
        Create TRAIN-* objects for training guide exercises.

        These are deterministic records referenced by name in the training
        documentation (operator.md, qa-inspector.md, etc.).
        """
        # Get part types from the manufacturing result or query
        part_types = manufacturing.get('part_types', []) if manufacturing else []
        if not part_types:
            part_types = list(PartTypes.objects.filter(tenant=self.tenant))

        seeder = TrainingExercisesSeeder(self.stdout, self.style, self.tenant, scale=self.scale)
        return seeder.seed(companies, users, part_types)

    def relative_date(self, days_offset):
        """
        Get a date relative to today.

        Args:
            days_offset: Number of days from today (negative for past)

        Returns:
            date object
        """
        return self.today + timedelta(days=days_offset)

    @property
    def verbose(self):
        return self._verbose

    @verbose.setter
    def verbose(self, value):
        self._verbose = value
