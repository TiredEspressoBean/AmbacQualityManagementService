"""
Demo orders seeder with preset orders matching DEMO_DATA_SYSTEM.md.

Creates:
- ORD-2024-0042: Midwest Fleet (in progress, 24 parts)
- ORD-2024-0038: Great Lakes Diesel (completed, 12 parts, triggered CAPA)
- ORD-2024-0048: Northern Trucking (pending, 8 parts)
"""

import zlib
from datetime import datetime, time, timedelta
from django.utils import timezone

from Tracker.models import (
    Orders, Parts, WorkOrder, Steps,
    OrdersStatus, WorkOrderStatus, WorkOrderPriority, PartsStatus,
    StepExecution, StepTransitionLog,
    Equipments, ProcessStep,
    FPIRecord, FPIStatus, FPIResult, PartTypes,
)

from ..base import BaseSeeder
from .routes import build_steps, route_steps


# Demo orders config matching DEMO_DATA_SYSTEM.md
# Note: Orders model uses order_number, name, company (FK), customer (FK to User),
# order_status, estimated_completion. It does NOT have: po_number, received_date,
# due_date, quantity, completed_date.
DEMO_ORDERS = [
    {
        'order_number': 'ORD-2024-0042',
        'name': 'Midwest Fleet Order - 30 Injectors',
        'company_name': 'Midwest Fleet Services',
        'days_ago': 10,
        'estimated_completion_days': 5,
        'status': OrdersStatus.IN_PROGRESS,
        'process': 'build',
        'work_order': {
            'ERP_id': 'WO-2024-0042-A',
            'priority': WorkOrderPriority.HIGH,
            'workorder_status': WorkOrderStatus.IN_PROGRESS,
            'created_days_ago': 9,
            'expected_completion_days': 4,
            'quantity': 24,
        },
        'parts': [
            # 16 finished: 10 already shipped, 6 waiting at Ship (the clerk's queue)
            {'serial': 'INJ-0042-001', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True},
            {'serial': 'INJ-0042-002', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True},
            {'serial': 'INJ-0042-003', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True},
            {'serial': 'INJ-0042-004', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True},
            {'serial': 'INJ-0042-005', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True},
            {'serial': 'INJ-0042-006', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True},
            {'serial': 'INJ-0042-007', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True},
            {'serial': 'INJ-0042-008', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True},
            {'serial': 'INJ-0042-009', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True},
            {'serial': 'INJ-0042-010', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True},
            {'serial': 'INJ-0042-011', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS},
            {'serial': 'INJ-0042-012', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS},
            {'serial': 'INJ-0042-013', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS},
            {'serial': 'INJ-0042-014', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS},
            {'serial': 'INJ-0042-015', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS},
            # Failed Flow Calibration, reworked, passed (QR-0042-016-NI → closed REWORK →
            # QR-0042-016-FT): its repeat visits give Operator Hours real rework time.
            {'serial': 'INJ-0042-016', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'reworked': True},
            # 2 quarantined
            {'serial': 'INJ-0042-017', 'step': 'Flow Calibration', 'part_status': PartsStatus.QUARANTINED},
            # 1 in rework
            {'serial': 'INJ-0042-019', 'step': 'Rework', 'part_status': PartsStatus.REWORK_IN_PROGRESS},
            # In progress at various steps
            {'serial': 'INJ-0042-018', 'step': 'Final Test', 'part_status': PartsStatus.IN_PROGRESS},
            {'serial': 'INJ-0042-020', 'step': 'Assembly', 'part_status': PartsStatus.IN_PROGRESS},
            {'serial': 'INJ-0042-021', 'step': 'Flow Calibration', 'part_status': PartsStatus.IN_PROGRESS},
            {'serial': 'INJ-0042-022', 'step': 'Wash', 'part_status': PartsStatus.IN_PROGRESS},
            # 1 scrapped
            {'serial': 'INJ-0042-023', 'step': None, 'part_status': PartsStatus.SCRAPPED},
            # 1 early stage
            # QA Inspector exercise 7.1: Casey is running its Machining.
            {'serial': 'INJ-0042-024', 'step': 'Machining', 'part_status': PartsStatus.IN_PROGRESS,
             'holder': 'casey.dual@demo.ambac.com'},
        ],
    },
    {
        'order_number': 'ORD-2024-0038',
        'name': 'Great Lakes Diesel Order - 12 Injectors',
        'company_name': 'Great Lakes Diesel',  # must match company.py's DEMO_COMPANIES
        'days_ago': 25,
        'estimated_completion_days': -5,  # already past due (shipped)
        'status': OrdersStatus.COMPLETED,
        'process': 'build',
        'shipped_days_ago': 6,
        'work_order': {
            'ERP_id': 'WO-2024-0038-A',
            'priority': WorkOrderPriority.NORMAL,
            'workorder_status': WorkOrderStatus.IN_PROGRESS,
            'created_days_ago': 24,
            'expected_completion_days': -6,
            'quantity': 12,
        },
        'parts': [
            # 11 shipped, 1 scrapped - the failures triggered CAPA-2024-003
            {'serial': 'INJ-0038-001', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True, 'reworked': False},
            {'serial': 'INJ-0038-002', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True, 'reworked': False},
            {'serial': 'INJ-0038-003', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True, 'reworked': True},
            {'serial': 'INJ-0038-004', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True, 'reworked': False},
            {'serial': 'INJ-0038-005', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True, 'reworked': False},
            {'serial': 'INJ-0038-006', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True, 'reworked': False},
            {'serial': 'INJ-0038-007', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True, 'reworked': True},
            # Accepted use-as-is (QR-0038-008-FT), so never reworked.
            {'serial': 'INJ-0038-008', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True, 'reworked': False},
            {'serial': 'INJ-0038-009', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True, 'reworked': False},
            # Scrapped at Flow Calibration (QR-0038-010-NI, SCRAP disposition) — never shipped.
            {'serial': 'INJ-0038-010', 'step': None, 'part_status': PartsStatus.SCRAPPED},
            {'serial': 'INJ-0038-011', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True, 'reworked': True},
            {'serial': 'INJ-0038-012', 'step': 'Ship', 'part_status': PartsStatus.IN_PROGRESS, 'ship': True, 'reworked': False},
        ],
    },
    {
        'order_number': 'ORD-2024-0048',
        'name': 'Northern Trucking Order - 8 Injectors',
        'company_name': 'Northern Trucking Co',
        'days_ago': 1,
        'estimated_completion_days': 10,
        'status': OrdersStatus.PENDING,
        'process': 'build',
        'work_order': {
            'ERP_id': 'WO-2024-0048-A',
            'priority': WorkOrderPriority.NORMAL,
            'workorder_status': WorkOrderStatus.PENDING,
            'created_days_ago': 1,
            'expected_completion_days': 10,
            'quantity': 8,
        },
        # Parts not yet created for pending order
        'parts': [],
    },
]


class DemoOrdersSeeder(BaseSeeder):
    """
    Creates preset orders with parts at various workflow stages.

    All data is deterministic - same result every time.
    """

    def __init__(self, stdout, style, tenant, scale='small'):
        super().__init__(stdout, style, scale=scale)
        self.tenant = tenant
        self.today = timezone.now()

    def seed(self, companies, users, part_types, process, equipment=None, build_process=None):
        """
        Create all demo orders.

        Args:
            companies: list of Companies objects
            users: dict with user lists
            part_types: list of PartTypes
            process: the Processes object to use
            build_process: the new-manufacture process; orders marked 'process': 'build'
                use it (falls back to ``process``)
            equipment: list of Equipments objects (optional)

        Returns:
            dict with created orders, work_orders, parts
        """
        self.log("Creating demo orders...")

        result = {
            'orders': [],
            'work_orders': [],
            'parts': [],
        }

        # Get company lookup by name
        company_map = {c.name: c for c in companies} if companies else {}

        # Get part type (default to first one)
        part_type = part_types[0] if part_types else None

        # A part's step is found in its own work order's route: names repeat.
        route_maps = {}

        for order_data in DEMO_ORDERS:
            # Get company by name
            company = company_map.get(order_data['company_name'])
            if company is None:
                # An order with no customer can't ship, and nothing else says so.
                self.log(f"  No company named {order_data['company_name']!r} for "
                         f"{order_data['order_number']}", warning=True)

            # Create order
            order = self._create_order(order_data, company)
            result['orders'].append(order)

            # Create work order
            wo_data = order_data.get('work_order')
            if wo_data:
                wo_process = (build_process if order_data.get('process') == 'build' and build_process
                              else process)
                work_order = self._create_work_order(wo_data, order, wo_process)
                result['work_orders'].append(work_order)

                # Create parts
                parts_list = order_data.get('parts', [])
                for part_index, part_data in enumerate(parts_list):
                    if work_order.process_id not in route_maps:
                        route_maps[work_order.process_id] = route_steps(work_order.process)
                    part = self._create_part(part_data, order, work_order, part_type,
                                             route_maps[work_order.process_id], part_index)
                    if part:
                        result['parts'].append(part)

        self.log(f"  Created {len(result['orders'])} orders")
        self.log(f"  Created {len(result['work_orders'])} work orders")
        self.log(f"  Created {len(result['parts'])} parts")

        return result

    def _create_order(self, order_data, company):
        """Create a single order.

        Orders model fields:
        - order_number: CharField (auto-generated if blank)
        - name: CharField
        - customer: FK to User (optional)
        - company: FK to Companies (optional)
        - order_status: CharField with OrdersStatus choices
        - estimated_completion: DateField (optional)
        - customer_note: TextField (optional)
        """
        estimated_completion = (self.today + timedelta(days=order_data['estimated_completion_days'])).date()

        defaults = {
            'name': order_data['name'],
            'company': company,
            'customer': None,  # Explicit: no customer user assigned
            'customer_note': None,  # Explicit: no notes
            'order_status': order_data['status'],
            'estimated_completion': estimated_completion,
            'original_completion_date': None,  # Explicit: not tracking original date
            # HubSpot fields - explicit nulls
            'current_hubspot_gate': None,
            'hubspot_deal_id': None,
            'last_synced_hubspot_stage': None,
            'hubspot_last_synced_at': None,
        }

        order, _ = Orders.objects.update_or_create(
            tenant=self.tenant,
            order_number=order_data['order_number'],
            defaults=defaults
        )
        # Placed `days_ago`, not at the seed's run time: the customer's order page
        # reads "Order placed" from it, beside shipments days old.
        if order_data.get('days_ago'):
            placed = self.today - timedelta(days=order_data['days_ago'])
            Orders.objects.filter(pk=order.pk).update(created_at=placed)
            order.created_at = placed

        return order

    def _create_work_order(self, wo_data, order, process):
        """Create a work order.

        WorkOrder model fields:
        - ERP_id: CharField (unique identifier)
        - related_order: FK to Orders
        - process: FK to Processes
        - workorder_status: CharField with WorkOrderStatus choices
        - priority: IntegerField with WorkOrderPriority choices
        - expected_completion: DateField (optional)
        - quantity: IntegerField
        - notes: TextField (optional)
        """
        expected_date = (self.today + timedelta(days=wo_data['expected_completion_days'])).date()

        defaults = {
            'related_order': order,
            'process': process,
            'workorder_status': wo_data['workorder_status'],
            'priority': wo_data['priority'],
            'expected_completion': expected_date,
            'quantity': wo_data.get('quantity', 1),
            'notes': '',  # Explicit: no notes
            'expected_duration': None,  # Explicit: no estimated duration
            'true_completion': None,  # Explicit: not yet completed
            'true_duration': None,  # Explicit: no actual duration
        }

        work_order, _ = WorkOrder.objects.update_or_create(
            tenant=self.tenant,
            ERP_id=wo_data['ERP_id'],
            defaults=defaults
        )

        return work_order

    def _create_part(self, part_data, order, work_order, part_type, step_map, part_index=0):
        """Create a part at specified step.

        Parts model fields:
        - ERP_id: CharField (serial number)
        - part_type: FK to PartTypes
        - order: FK to Orders
        - work_order: FK to WorkOrder
        - step: FK to Steps (current step)
        - part_status: CharField with PartsStatus choices
        """
        current_step = step_map.get(part_data.get('step')) if part_data.get('step') else None
        part_status = part_data['part_status']

        # Determine sampling requirement (every 5th part at QA steps)
        qa_steps = {'Body Inspection', 'Flow Calibration', 'Final Test',
                    'Flow Testing', 'Nozzle Inspection'}
        step_name = part_data.get('step')
        requires_sampling = (
            step_name in qa_steps and
            part_index % 5 == 0 and
            part_status in [PartsStatus.IN_PROGRESS, PartsStatus.AWAITING_QA]
        )

        # Parts requiring sampling at QA steps should be AWAITING_QA
        if requires_sampling and part_status == PartsStatus.IN_PROGRESS:
            part_status = PartsStatus.AWAITING_QA

        # First part is FPI candidate
        is_fpi_candidate = (part_index == 0)

        # Track rework count from config
        rework_count = 1 if part_data.get('reworked') else 0

        part, _ = Parts.objects.update_or_create(
            tenant=self.tenant,
            ERP_id=part_data['serial'],
            defaults={
                'part_type': part_type,
                'order': order,
                'work_order': work_order,
                'step': current_step,
                'part_status': part_status,
                # Sampling fields
                'requires_sampling': requires_sampling,
                'sampling_rule': None,
                'sampling_ruleset': None,
                'sampling_context': {'trigger_reason': 'PERIODIC_SAMPLING'} if requires_sampling else {},
                # Rework tracking
                'total_rework_count': rework_count,
                # Export control fields
                'itar_controlled': False,
                'eccn': '',
                'export_license_required': False,
                'country_of_origin': '',
                # FPI fields
                'is_fpi_candidate': is_fpi_candidate,
                'fpi_override_reason': '',
            }
        )

        return part

    def seed_workflow_execution(self, process, users, equipment=None):
        # ``process`` is kept for the caller's signature; each part walks the route of
        # its own work order's process (reman or new build).
        """
        Create workflow execution data for existing parts.

        Creates:
        - StepExecution records showing part progression through workflow
        - StepTransitionLog entries showing part transitions
        - equipment attribution on each StepExecution (which machine ran it)

        Args:
            process: the Processes object
            users: dict with user lists (employees, managers, etc)
            equipment: list of Equipments objects (optional)

        Returns:
            dict with counts of created records
        """
        self.log("Creating workflow execution data...")

        result = {
            'step_executions': 0,
            'step_transitions': 0,
            'equipment_usage': 0,
        }

        # Get all parts from demo orders
        parts = Parts.objects.filter(
            tenant=self.tenant,
            ERP_id__startswith='INJ-'
        )

        # Each process's main route, in order. Rework steps sit off the main line
        # (reached by fail edges), so a part's history doesn't walk through them.
        routes = {}

        def route_of(proc):
            if proc.pk not in routes:
                routes[proc.pk] = [ps.step for ps in ProcessStep.objects.filter(process=proc)
                                   .select_related('step').order_by('order')
                                   if ps.step.step_type != 'REWORK']
            return routes[proc.pk]

        # Get equipment by name for specific steps
        equipment_map = {}
        if equipment:
            equipment_map = {eq.name: eq for eq in equipment}

        # Map steps to equipment
        step_equipment_map = {
            'Machining': ['CNC Lathe HL-1'],
            'Precision Grinding': ['Cylindrical Grinder GR-1'],
            'Wash': ['Ultrasonic Cleaner UC-1'],
            'Body Inspection': ['CMM Zeiss-1'],
            'Flow Calibration': ['Flow Test Stand #1', 'Flow Test Stand #2'],
            'Flow Testing': ['Flow Test Stand #1', 'Flow Test Stand #2'],
            'Assembly': ['Torque Wrench TW-25', 'Torque Wrench TW-26'],
            'Reassembly': ['Torque Wrench TW-25', 'Torque Wrench TW-26'],
            'Cleaning': ['Ultrasonic Cleaner UC-1'],
            'Final Test': ['Final Test Bench FTB-1'],
            'Marking & Packaging': ['Packaging Station PK-1'],
        }

        # Get operators: floor staff, not every employee
        operators = users.get('operators') or users.get('employees', [])
        if not operators:
            operators = [None]
        # The Ship step is the shipping clerk's, not a floor operator's.
        by_email = users.get('by_email', {})
        self._shipper = by_email.get('rosa.ship@demo.ambac.com')
        # A part's open step can be pinned to a person a track names ('holder').
        self._holders = {p['serial']: by_email.get(p['holder'])
                         for o in DEMO_ORDERS for p in o.get('parts', []) if p.get('holder')}

        for part in parts:
            ordered_steps = route_of(part.work_order.process) if part.work_order_id else []
            if not ordered_steps:
                continue
            # Determine which steps the part has completed
            current_step = part.step
            if current_step is not None and current_step.step_type == 'REWORK':
                # In rework after failing the flow test: the main line up to and including
                # that test is history, and Rework is where it is now.
                ft = next((i for i, s in enumerate(ordered_steps)
                           if s.name in ('Flow Calibration', 'Flow Testing')), None)
                if ft is not None:
                    ordered_steps = ordered_steps[:ft + 1] + [current_step]

            # Skip scrapped/cancelled parts with no step
            if not current_step and part.part_status in [PartsStatus.SCRAPPED, PartsStatus.CANCELLED]:
                continue

            # Find current step position
            current_step_idx = None
            for idx, step in enumerate(ordered_steps):
                if step == current_step:
                    current_step_idx = idx
                    break

            # If part is complete, it went through all steps
            if part.part_status == PartsStatus.COMPLETED:
                # Set to last step (Complete)
                current_step_idx = len(ordered_steps) - 1

            if current_step_idx is None:
                continue

            # Check if part was reworked (from DEMO_ORDERS data)
            part_reworked = False
            for order_data in DEMO_ORDERS:
                for part_data in order_data.get('parts', []):
                    if part_data['serial'] == part.ERP_id and part_data.get('reworked'):
                        part_reworked = True
                        break

            # The history has to END in the past, before the work order's due date when
            # that has passed: part.created_at is the seed's own run time (auto_now_add),
            # and starting from it put a shipped order's work tomorrow, with the open
            # last step exiting before it entered. Count back from the end instead, one
            # weekday shift slot per visit (a reworked step is visited twice), so the
            # work sits inside the seeded attendance rather than round the clock.
            history_end = self.today - timedelta(hours=2)
            due = getattr(part.work_order, 'expected_completion', None) if part.work_order_id else None
            if due is not None:
                due_at = due if hasattr(due, 'hour') else timezone.make_aware(
                    datetime.combine(due, time(17, 0)))
                if due_at < history_end:
                    history_end = due_at - timedelta(days=1)
            # Reworked at the test it failed (nozzle reseated, retested): a second visit
            # there, right after the failed one.
            reworked_steps = ('Flow Calibration', 'Flow Testing')
            visits = sum(2 if part_reworked and ordered_steps[i].name in reworked_steps else 1
                         for i in range(current_step_idx + 1))
            slots = iter(self._shift_slots_before(history_end, visits))

            # Create executions for completed steps
            for idx in range(current_step_idx + 1):
                step = ordered_steps[idx]

                # Determine if this is a rework visit
                visit_number = 1
                if part_reworked and step.name in reworked_steps:
                    # These steps were visited twice due to rework: the first visit
                    self._create_step_execution_record(
                        part, step, 1, next(slots) - timedelta(minutes=5), operators,
                        step_equipment_map, equipment_map,
                        completed=(idx < current_step_idx), result=result
                    )
                    visit_number = 2

                # Create the execution record (started_at = the slot)
                self._create_step_execution_record(
                    part, step, visit_number, next(slots) - timedelta(minutes=5), operators,
                    step_equipment_map, equipment_map,
                    completed=(idx < current_step_idx), result=result
                )

        self.log(f"  Created {result['step_executions']} step executions")
        self.log(f"  Created {result['step_transitions']} step transitions")
        self.log(f"  Set {result['equipment_usage']} step-execution equipment attributions")

        return result

    # Where a step's work may start on a weekday, plant time. Each run is ~45 min and
    # the slots sit inside the seeded attendance (time_entries.py: 07:00–15:30 with a
    # 09:00 break and 12:00 lunch), with gaps between them — so direct hours derived
    # from these records (services/mes/labor_report.py) land on shift and leave some
    # time unallocated, as on a real floor.
    _SHIFT_SLOTS = ((7, 20), (9, 30), (10, 45), (13, 0), (14, 15))

    def _shift_slots_before(self, end, n):
        """The `n` latest shift slots strictly before `end` (each run finishing by
        then), oldest first."""
        from Tracker.services.core.clock import plant_tz
        tz = plant_tz(self.tenant)
        run = timedelta(minutes=50)
        slots = []
        day = timezone.localtime(end, tz).date()
        while len(slots) < n:
            if day.weekday() < 5:
                for hh, mm in reversed(self._SHIFT_SLOTS):
                    at = timezone.make_aware(datetime(day.year, day.month, day.day, hh, mm), tz)
                    if at + run <= end:
                        slots.append(at)
                        if len(slots) == n:
                            break
            day -= timedelta(days=1)
        return list(reversed(slots))

    def _create_step_execution_record(self, part, step, visit_number, entry_time,
                                     operators, step_equipment_map, equipment_map,
                                     completed=True, result=None):
        """
        Create StepExecution (+ equipment attribution) and StepTransitionLog records.

        Args:
            part: Parts object
            step: Steps object
            visit_number: int (1 for first visit, 2+ for rework)
            entry_time: datetime when part entered step
            operators: list of User objects
            step_equipment_map: dict mapping step name to equipment names
            equipment_map: dict mapping equipment name to Equipments objects
            completed: bool (True if step is completed, False if in progress)
            result: dict to track counts

        Returns:
            datetime for next step entry
        """
        if result is None:
            result = {'step_executions': 0, 'step_transitions': 0, 'equipment_usage': 0}

        # Pick an operator (deterministic based on part serial and step)
        # (crc32, not hash(): str hashing is salted per process, so hash() reassigned
        # every reseed.)
        # Work today — left running, or started today — is never Mike's or Dave's: Mike
        # starts his shift in the Operator track (not clocked in yet), and Dave is off
        # sick in the Shift Lead track. Their work is the history before today.
        from Tracker.services.core.clock import plant_tz, tenant_today
        works_today = (not completed or timezone.localtime(entry_time, plant_tz(self.tenant)).date()
                       == tenant_today(self.tenant))
        if works_today:
            away = ('mike.ops@demo.ambac.com', 'dave.wilson@demo.ambac.com')
            operators = [u for u in operators if getattr(u, 'email', None) not in away] or operators
        operator_idx = zlib.crc32(f"{part.ERP_id}-{step.name}-{visit_number}".encode()) % len(operators)
        operator = operators[operator_idx]
        if not completed and getattr(self, '_holders', {}).get(part.ERP_id):
            operator = self._holders[part.ERP_id]
        if step.name == 'Ship' and getattr(self, '_shipper', None):
            operator = self._shipper

        # Calculate timing
        # ~45 min per step, so a run ends before the next shift slot starts (the
        # slots sit 65–135 min apart).
        step_duration = timedelta(minutes=45)
        started_at = entry_time + timedelta(minutes=5)
        exited_at = started_at + step_duration if completed else None
        if not completed:
            # Still running: started today. A run opened days ago and never exited
            # counts against every shift since (labor_report), soaking up whole days
            # of seeded attendance as "direct" time no real operator worked.
            started_at = max(started_at, self.today - timedelta(minutes=30))

        # Determine next step for completed executions
        next_step = None
        if completed and not step.is_terminal:
            # Look up next step in process (simplified - assumes linear flow)
            process_steps = ProcessStep.objects.filter(
                process=part.work_order.process
            ).select_related('step').order_by('order')

            steps_list = [ps.step for ps in process_steps]
            try:
                current_idx = steps_list.index(step)
                if current_idx + 1 < len(steps_list):
                    next_step = steps_list[current_idx + 1]
            except (ValueError, IndexError):
                pass

        # Create or update StepExecution
        # Note: StepExecution doesn't have unique_together, so we check for existing first
        execution = StepExecution.objects.filter(
            tenant=self.tenant,
            part=part,
            step=step,
            visit_number=visit_number
        ).first()

        if execution:
            # Update existing
            StepExecution.objects.filter(pk=execution.pk).update(
                entered_at=entry_time,
                started_at=started_at,
                exited_at=exited_at,
                assigned_to=operator,
                completed_by=operator if completed else None,
                next_step=next_step,
                status='COMPLETED' if completed else 'IN_PROGRESS',
                created_at=entry_time,
                updated_at=exited_at or entry_time
            )
            created = False
        else:
            # Create new
            execution = StepExecution.objects.create(
                tenant=self.tenant,
                part=part,
                step=step,
                visit_number=visit_number,
                entered_at=entry_time,
                started_at=started_at,
                exited_at=exited_at,
                assigned_to=operator,
                completed_by=operator if completed else None,
                next_step=next_step,
                status='COMPLETED' if completed else 'IN_PROGRESS',
            )
            # entered_at is auto_now_add: Django overwrites it on insert, so a backdated
            # value only sticks through a queryset update (as the reman seed does).
            StepExecution.objects.filter(pk=execution.pk).update(entered_at=entry_time)
            result['step_executions'] += 1
            created = True

            # Backdate the execution
            StepExecution.objects.filter(pk=execution.pk).update(
                created_at=entry_time,
                updated_at=exited_at or entry_time
            )

        # Create StepTransitionLog for when part entered this step
        # Check if transition already exists (StepTransitionLog doesn't enforce uniqueness)
        transition_exists = StepTransitionLog.objects.filter(
            tenant=self.tenant,
            part=part,
            step=step,
            timestamp=entry_time
        ).exists()

        if not transition_exists:
            StepTransitionLog.objects.create(
                tenant=self.tenant,
                part=part,
                step=step,
                timestamp=entry_time,
                operator=operator,
            )
            result['step_transitions'] += 1

        # Record the production machine that ran this step as a StepExecutionEquipment
        # link (plan #1). One machine per step.
        equipment_names = step_equipment_map.get(step.name, [])
        if equipment_names:
            from Tracker.models.qms import EquipmentRole, StepExecutionEquipment
            eq_name = equipment_names[0]
            if len(equipment_names) > 1:
                eq_idx = zlib.crc32(f"{part.ERP_id}-{step.name}".encode()) % len(equipment_names)
                eq_name = equipment_names[eq_idx]
            equipment_obj = equipment_map.get(eq_name)
            if equipment_obj:
                _, made = StepExecutionEquipment.objects.get_or_create(
                    step_execution=execution, equipment=equipment_obj,
                    role=EquipmentRole.PRODUCTION,
                )
                result['equipment_usage'] += int(made)

        # Return next entry time
        return exited_at if exited_at else started_at

    def seed_shipments(self, users):
        """Ship the finished units marked 'ship' through the shipping service, one
        shipment per order: each completes its Ship step (gate and all), so the units
        end SHIPPED, the order shows a shipment and Great Lakes' work order completes.
        The rest of Midwest's finished units stay at Ship — the clerk's queue."""
        from Tracker.models import CustomerShipment
        from Tracker.services.mes.shipping import ship

        self.log("Shipping finished units...")
        clerk = (users.get('by_email', {}).get('rosa.ship@demo.ambac.com')
                 or (users.get('managers') or users.get('employees') or [None])[0])
        shipped = 0
        for order_data in DEMO_ORDERS:
            serials = [p['serial'] for p in order_data.get('parts', []) if p.get('ship')]
            parts = list(Parts.objects.filter(  # tenant-safe: explicit tenant filter
                tenant=self.tenant, ERP_id__in=serials, customer_shipment__isnull=True))
            if not parts:
                continue
            shipment = ship(tenant=self.tenant, user=clerk, parts=parts, carrier='UPS Freight',
                            tracking_number=f"1Z-DEMO-{order_data['order_number'][-4:]}",
                            reference=order_data['order_number'])
            # shipped_at defaults to now; backdate to the story's ship date.
            CustomerShipment.objects.filter(pk=shipment.pk).update(  # tenant-safe: by pk
                shipped_at=self.today - timedelta(days=order_data.get('shipped_days_ago', 1)))
            shipped += len(parts)
        self.log(f"  Shipped {shipped} units")
        return {'shipped': shipped}

    def seed_fpi_records(self, work_orders, part_types, users, equipment):
        """
        Create First Piece Inspection records for demo work orders.

        FPI verifies setup correctness before full production begins.
        Creates deterministic FPI records for key inspection steps.
        """
        self.log("Creating demo FPI records...")

        fpi_count = 0
        qa_staff = users.get('qa_staff', users.get('employees', []))

        # Demo FPI configurations - deterministic data
        demo_fpi_configs = {
            'WO-2024-0042-A': [
                {'step': 'Body Inspection', 'status': FPIStatus.PASSED, 'result': FPIResult.PASS},
                {'step': 'Flow Calibration', 'status': FPIStatus.PASSED, 'result': FPIResult.PASS},
                {'step': 'Final Test', 'status': FPIStatus.PASSED, 'result': FPIResult.PASS},
            ],
            'WO-2024-0038-A': [
                {'step': 'Body Inspection', 'status': FPIStatus.PASSED, 'result': FPIResult.PASS},
                {'step': 'Flow Calibration', 'status': FPIStatus.FAILED, 'result': FPIResult.FAIL},  # Failed - led to CAPA
                {'step': 'Final Test', 'status': FPIStatus.PASSED, 'result': FPIResult.PASS},
            ],
            'WO-2024-0048-A': [
                {'step': 'Body Inspection', 'status': FPIStatus.PENDING, 'result': ''},  # Pending - new order
            ],
        }

        equipment_map = {e.name: e for e in equipment} if equipment else {}

        # Get part type for FPI records
        part_type = part_types[0] if part_types else None

        for work_order in work_orders:
            fpi_config = demo_fpi_configs.get(work_order.ERP_id, [])
            if not fpi_config:
                continue

            # Get first part as designated FPI part
            first_part = work_order.parts.order_by('ERP_id').first()

            steps = route_steps(work_order.process)
            for fpi_data in fpi_config:
                step = steps.get(fpi_data['step'])
                if not step:
                    continue

                # Determine inspector based on status
                inspector = None
                inspected_at = None
                if fpi_data['status'] in [FPIStatus.PASSED, FPIStatus.FAILED]:
                    inspector = qa_staff[0] if qa_staff else None
                    inspected_at = self.today - timedelta(days=1)

                # Select equipment based on step
                step_equipment = None
                if 'Flow' in fpi_data['step']:
                    step_equipment = equipment_map.get('Flow Test Stand #1')
                elif 'Test' in fpi_data['step']:
                    step_equipment = equipment_map.get('Test Bench #1')

                # No first piece, no FPI: a PENDING record on a work order with no parts
                # is a "First piece waiting" banner that sign-off can only refuse ("No
                # first piece has reached this step yet - nothing to inspect."). The real
                # path (FPIRecord get_or_create) refuses it too.
                if first_part is None:
                    continue
                fpi, created = FPIRecord.objects.update_or_create(
                    tenant=self.tenant,
                    work_order=work_order,
                    step=step,
                    part_type=part_type,
                    defaults={
                        'designated_part': first_part,
                        'equipment': step_equipment,
                        'shift_date': (self.today - timedelta(days=2)).date(),
                        'status': fpi_data['status'],
                        'result': fpi_data['result'],
                        'inspected_by': inspector,
                        'inspected_at': inspected_at,
                    }
                )

                # Raised when the first piece finished the step, bought off a little
                # after — dated with its visit, not the seed's run time.
                visit = (StepExecution.objects.filter(part=first_part, step=step,
                                                      exited_at__isnull=False)
                         .order_by('visit_number').first())
                if visit is not None:
                    dated = {'created_at': visit.exited_at,
                             'shift_date': timezone.localtime(visit.exited_at).date()}
                    if inspected_at is not None:
                        dated['inspected_at'] = min(visit.exited_at + timedelta(minutes=15),
                                                    self.today)
                    FPIRecord.objects.filter(pk=fpi.pk).update(**dated)

                if created:
                    fpi_count += 1

        self.log(f"  Created {fpi_count} FPI records")

    def seed_batch_executions(self, process, users):
        """Seed batch-execution history at the new-build Wash step.

        Wash is a batch step (requires_batch_completion + a BATCH-scope
        substep): bodies are washed together in loads. Parts already past
        Wash get sealed historical loads; one work order with parts still
        at Wash gets an open (unsealed) load, so the batch list/detail and
        the operator batch panel have real data to show.
        """
        from collections import defaultdict
        from django.contrib.auth import get_user_model
        from django.utils import timezone
        from Tracker.models import BatchExecution, ProcessStep, Parts

        self.log("Creating batch execution history (Wash loads)...")

        # The seeded orders are new builds: their wash loads are at Build's Wash.
        cleaning = build_steps(self.tenant).get('Wash')
        if cleaning is None:
            self.log("  No Wash step found; skipping batch executions", warning=True)
            return {'batch_executions': 0}

        route_ps = ProcessStep.objects.filter(
            process__in=ProcessStep.objects.filter(step=cleaning).values('process'))
        order_of = {(ps.process_id, ps.step_id): ps.order for ps in route_ps}

        # A real user for started_by (non-null PROTECT FK).
        operator = (users.get('operators') or users.get('employees') or users.get('managers') or [None])[0]
        if operator is None:
            operator = get_user_model().objects.filter(tenant=self.tenant, is_active=True).first()
        if operator is None:
            self.log("  No user available for started_by; skipping batch executions", warning=True)
            return {'batch_executions': 0}

        # Ordered: unordered, Postgres returned the parts in whatever order it liked, so
        # which units shared a basket — and so which ones a failed cycle contained —
        # changed from run to run (the demo-seed test's 5 != 6 flake, 2026-11-03).
        parts = Parts.objects.filter(
            tenant=self.tenant, ERP_id__startswith='INJ-'
        ).select_related('work_order', 'step').order_by('work_order__ERP_id', 'ERP_id')

        past = defaultdict(list)  # parts that already cleaned -> sealed loads
        at = defaultdict(list)    # parts still at Cleaning -> one open load
        for p in parts:
            if not p.work_order_id or not p.step_id:
                continue
            o = order_of.get((p.work_order.process_id, p.step_id))
            cleaning_order = order_of.get((p.work_order.process_id, cleaning.id))
            if o is None or cleaning_order is None:
                continue
            if o > cleaning_order:
                past[p.work_order_id].append(p)
            elif o == cleaning_order:
                at[p.work_order_id].append(p)

        now = timezone.now()
        count = 0

        # Completed historical loads — chunk each WO's cleaned parts into baskets. Each
        # has its three phases: loaded (attended), sealed (the wash runs), completed.
        for wo_parts in past.values():
            wo = wo_parts[0].work_order
            for i in range(0, len(wo_parts), 6):
                load = wo_parts[i:i + 6]
                be = BatchExecution.objects.create(
                    tenant=self.tenant, work_order=wo, step=cleaning, started_by=operator,
                )
                be.parts.set(load)
                started = now - timedelta(days=8, hours=i)
                sealed = started + timedelta(minutes=15)
                # The run: about half an hour, varying a little load to load (by the
                # load count — `i` steps by 6, so `i % 3` never varied).
                completed = sealed + timedelta(minutes=28 + (count % 5))
                # started_at is auto_now_add; .update() bypasses it to backdate.
                BatchExecution.objects.filter(pk=be.pk).update(
                    started_at=started, sealed_at=sealed, completed_at=completed,
                    completed_by=operator,
                )
                count += 1

        # One open (loading, not yet sealed) load for a WO that still has parts at Cleaning.
        for wo_parts in at.values():
            wo = wo_parts[0].work_order
            be = BatchExecution.objects.create(
                tenant=self.tenant, work_order=wo, step=cleaning, started_by=operator,
            )
            be.parts.set(wo_parts[:6])
            BatchExecution.objects.filter(pk=be.pk).update(started_at=now - timedelta(hours=2))
            count += 1
            break

        self.log(f"  Created {count} batch executions")
        return {'batch_executions': count}

    def backfill_batch_cycle_captures(self, users):
        """Seed a bath-temperature reading on each sealed Cleaning load.

        Runs AFTER the DWI phase (it needs the wash inspection substep to
        exist). Uses the real submit_substep path, so each load gets a batch
        StepExecutionMeasurement + a batch QualityReport exactly as a live
        capture would — which is what the part traveler reads to show
        "this cycle reading came from the load you shared with N parts".
        One load runs hot (out of spec) so the FAIL verdict has demo data too.
        """
        from Tracker.models import (
            BatchExecution, MeasurementDefinition, Substep,
            StepExecutionMeasurement, QualityReports,
        )
        from Tracker.services.dwi.operator_capture import submit_substep

        self.log("Backfilling batch cycle readings (Wash loads)...")

        wash = build_steps(self.tenant).get('Wash')
        # The wash's batch substeps in their order: the seal point ("Start the wash
        # cycle" — loaded, cycle running) then the completion checks ("Finish the
        # wash cycle" — bath temperature, cycle complete, release). Each load replays
        # both, as an operator would have.
        substeps = list(Substep.objects.filter(
            tenant=self.tenant, step=wash, scope='batch', archived=False,
        ).order_by('order'))
        md = MeasurementDefinition.objects.filter(
            tenant=self.tenant, label='Bath Temperature', step=wash,
        ).first()
        if not any(s.is_inspection_point for s in substeps) or md is None:
            self.log("  Wash inspection substep / Bath Temperature def missing; "
                     "skipping batch captures", warning=True)
            return {'batch_captures': 0}

        operator = (users.get('operators') or users.get('employees') or users.get('managers') or [None])[0]

        # Each substep's schema nodes; submit_substep validates captures against
        # these node_ids, so every required node must be answered.
        def _schema(substep):
            nodes = []

            def _collect(node):
                if isinstance(node, dict):
                    attrs = node.get('attrs') or {}
                    if node.get('type') and attrs.get('node_id'):
                        nodes.append((node['type'], attrs))
                    for v in node.values():
                        _collect(v)
                elif isinstance(node, list):
                    for v in node:
                        _collect(v)

            _collect(substep.body_blocks)
            return nodes

        # Both are replayed — the step runs its substeps in order, so the completion
        # checks need the seal point recorded first. But confirming the seal point
        # runs a real seal, which refuses a historical load whose parts have long
        # since shipped; its seal time is seeded on the load already. So for the
        # replay only, the seal point is recorded as a plain batch capture (its flag
        # lifted) and the flag is put back after.
        schemas = [(s, _schema(s)) for s in substeps]
        seal_ids = [s.id for s in substeps if s.seals_load]
        Substep.objects.filter(id__in=seal_ids).update(seals_load=False)
        for s in substeps:  # submit_substep reads the flag off the instance
            s.seals_load = False

        # Ordered fully: every work order's first load starts at the same backdated
        # time, so `started_at` alone left the tie — and with it which load ran hot —
        # to the database.
        batches = list(BatchExecution.objects.filter(
            tenant=self.tenant, step=wash, sealed_at__isnull=False,
        ).select_related('work_order').order_by('started_at', 'work_order__ERP_id', 'id'))

        # One load runs hot (71 > USL) → a FAIL cycle, and a failed cycle CONTAINS its
        # load: every member still in production is quarantined (batch_disposition). So
        # the hot load is one whose units have all moved past containment (shipped or
        # completed): the FAIL verdict has demo data without quarantining units other
        # exhibits rely on — a live unit in it left a Ship-step injector quarantined.
        from Tracker.services.qms.quality_report import NOT_QUARANTINED_ON_FAIL
        contained_none = [be for be in batches
                          if not be.parts.exclude(part_status__in=NOT_QUARANTINED_ON_FAIL).exists()]
        hot_load = (contained_none or batches)[-1] if len(batches) > 1 else None

        count = 0
        for i, be in enumerate(batches):
            # Mostly in-spec (58–62 within 55–65); one load runs hot.
            hot = be is hot_load
            temp = 71.0 if hot else 58.0 + (i % 5)
            # The completion checks are signed when the run is done.
            signed_at = (be.completed_at or be.sealed_at or be.started_at or timezone.now()).isoformat()

            def _caps(nodes):
                caps = []
                for node_type, attrs in nodes:
                    if node_type == 'measurementInput':
                        caps.append({
                            "node_id": attrs['node_id'], "kind": "measurement",
                            "measurement_definition_id": attrs.get('measurement_definition_id') or str(md.id),
                            "value_numeric": temp,
                        })
                    elif node_type == 'attestationCheckpoint':
                        if attrs.get('kind') == 'signature':
                            # A signature block wants a signature, not a tick. Seeded
                            # history has no password behind it (preverified below), so
                            # it records as an unverified signature rather than
                            # pretending someone re-authenticated for it.
                            caps.append({
                                "node_id": attrs['node_id'], "kind": "attestation",
                                "signature": {
                                    "user_id": operator.pk,
                                    "username": operator.get_username(),
                                    "signed_at": signed_at,
                                },
                                "meaning": attrs.get('label') or 'Signed',
                            })
                        else:
                            caps.append({
                                "node_id": attrs['node_id'], "kind": "attestation",
                                "confirm": True, "meaning": attrs.get('label') or 'Confirmed',
                            })
                return caps

            # preverified: the seed replays history; nobody can re-enter a password
            # for it, so a verified-signature substep records its method as NONE.
            # The load's captures belong to its open phase, so the replay reopens it,
            # captures the seal point and the completion checks in order, and puts its
            # real seal and completion times back after.
            phases = {'sealed_at': be.sealed_at, 'completed_at': be.completed_at,
                      'completed_by': be.completed_by}
            BatchExecution.objects.filter(pk=be.pk).update(sealed_at=None, completed_at=None)
            be.sealed_at = be.completed_at = None
            for substep, nodes in schemas:
                submit_substep(
                    substep=substep, batch_execution=be, user=operator, captures=_caps(nodes),
                    preverified=True,
                )
                be.refresh_from_db()
            BatchExecution.objects.filter(pk=be.pk).update(**phases)
            be.refresh_from_db()
            # Backdate the reading + report to when the run finished (submit_substep
            # stamps 'now'); .update() bypasses auto_now.
            when = be.completed_at or be.sealed_at or be.started_at
            if when:
                StepExecutionMeasurement.objects.filter(batch_execution=be).update(recorded_at=when)
                QualityReports.objects.filter(batch_execution=be).update(created_at=when, updated_at=when)
            count += 1
            if hot and when:
                self._close_hot_load(be, users, when)

        # The seal point is the seal point again for every live load from here on.
        Substep.objects.filter(id__in=seal_ids).update(seals_load=True)

        self._seal_running_exhibit(wash, operator)

        self.log(f"  Backfilled {count} batch cycle readings"
                 f"{' (incl. 1 FAIL)' if len(batches) > 1 else ''}")
        return {'batch_captures': count}

    # The wash tank's temperature logger: one reading every 30 s while a load runs.
    BATH_LOG_INTERVAL = timedelta(seconds=30)

    def log_bath_temperature_trace(self):
        """The wash tank's logger trace through each sealed load's run.

        A logger posts the bath temperature against the load (the step-measurement
        API, no substep), so these readings are process data for SPC, not checks:
        ~60 a load gives the Wash Bath Temperature chart 20+ subgroups at every
        subgroup size the SPC page offers (2–25), so Cp/Cpk shows and moves with n.
        The single checked reading on the load's completion substep stays what the
        traveler shows. Runs after the QA and operator walks: their finished loads
        count too, and the order loads alone are too few for n=25.

        The tank holds 60 °C (σ ≈ 1.1 °C, Cp ≈ 1.4 — capable, not by a wide margin).
        No thermostat wave in it: a slow cycle moves the subgroup means together and
        trips the zone and run rules all over a stable process. The
        hot load — the one whose check read 71 °C — is the heater sticking on: its
        trace climbs from 60 to 71 over the run's last quarter, the out-of-control point the
        CAPA from SPC is raised on (capa.py, seed_spc_capa).
        """
        import random
        from Tracker.models import BatchExecution, MeasurementDefinition, QualityReports, StepExecutionMeasurement

        self.log("Logging the wash tank's bath temperature through each load...")
        wash = build_steps(self.tenant).get('Wash')
        md = MeasurementDefinition.objects.filter(
            tenant=self.tenant, label='Bath Temperature', step=wash).first()
        if wash is None or md is None:
            self.log("  Wash / Bath Temperature def missing; skipping the logger trace", warning=True)
            return {'bath_log_readings': 0}

        loads = list(BatchExecution.objects.filter(
            tenant=self.tenant, step=wash, sealed_at__isnull=False, completed_at__isnull=False,
        ).order_by('sealed_at', 'work_order__ERP_id', 'id'))
        hot_ids = set(QualityReports.objects.filter(
            tenant=self.tenant, batch_execution__in=loads, status='FAIL',
        ).values_list('batch_execution_id', flat=True))

        rows, times = [], []
        for be in loads:
            rng = random.Random(zlib.crc32(f"bath-log-{be.work_order.ERP_id}-{be.sealed_at:%Y%m%d%H%M}".encode()))
            run = (be.completed_at - be.sealed_at).total_seconds()
            steps = int(run // self.BATH_LOG_INTERVAL.total_seconds())
            for k in range(steps + 1):
                at = be.sealed_at + k * self.BATH_LOG_INTERVAL
                stuck = (k / steps - 0.75) / 0.25  # the heater sticks on for the last quarter
                if be.id in hot_ids and stuck > 0:
                    temp = 60.0 + 11.0 * stuck + rng.gauss(0, 0.3)
                else:
                    temp = 60.0 + rng.gauss(0, 1.1)
                m = StepExecutionMeasurement(
                    tenant=self.tenant, batch_execution=be, measurement_definition=md,
                    value=round(temp, 2), recorded_by=be.started_by,
                )
                m.is_within_spec = m.evaluate_spec()
                rows.append(m)
                times.append(at)
        StepExecutionMeasurement.objects.bulk_create(rows)
        # recorded_at is auto_now_add: bulk_create stamps every row (and the instance)
        # with now. The logger's times go back on afterwards.
        for m, at in zip(rows, times):
            m.recorded_at = at
        StepExecutionMeasurement.objects.bulk_update(rows, ['recorded_at'], batch_size=500)

        self.log(f"  Logged {len(rows)} bath temperatures across {len(loads)} loads")
        return {'bath_log_readings': len(rows)}

    def _seal_running_exhibit(self, wash, operator):
        """A load that is running right now: WO-2024-0042-A's open Wash load, sealed
        about 20 minutes ago through the real capture (its "Start the wash cycle"
        confirmed) and not yet completed. It is what an operator comes back to — Resume
        lists it as "Running · sealed … ago", its completion checks wait, and Complete
        load refuses until they're done. Dave's WO-OPS-02 load stays loading: the
        Operator track takes it over and seals it."""
        from Tracker.models import BatchExecution, Substep
        from Tracker.services.dwi.operator_capture import submit_substep

        be = (BatchExecution.objects
              .filter(tenant=self.tenant, step=wash, archived=False, sealed_at__isnull=True,
                      work_order__ERP_id='WO-2024-0042-A')
              .first())
        seal = Substep.objects.filter(tenant=self.tenant, step=wash, archived=False,
                                      seals_load=True).first()
        if be is None or seal is None or operator is None:
            return
        caps = []

        def _collect(node):
            if isinstance(node, dict):
                attrs = node.get('attrs') or {}
                if node.get('type') == 'attestationCheckpoint' and attrs.get('node_id'):
                    caps.append({"node_id": attrs['node_id'], "kind": "attestation",
                                 "confirm": True, "meaning": attrs.get('label') or 'Confirmed'})
                for v in node.values():
                    _collect(v)
            elif isinstance(node, list):
                for v in node:
                    _collect(v)

        _collect(seal.body_blocks)
        submit_substep(substep=seal, batch_execution=be, user=operator, captures=caps,
                       preverified=True)
        now = timezone.now()
        BatchExecution.objects.filter(pk=be.pk).update(
            started_at=now - timedelta(minutes=33), sealed_at=now - timedelta(minutes=20))
        self.log("  WO-2024-0042-A's Wash load sealed and left running")

    def _close_hot_load(self, be, users, when):
        """Decide the hot load's disposition the way QA would have at the time.

        The FAIL cycle opens an unassigned batch disposition. This load is history
        (its parts moved on long ago), so it can't sit in today's QA queue: the QA
        manager takes it, contains it, and accepts the load on an engineering
        concession — bath temperature is a cleaning-efficacy limit, not geometry.
        """
        from Tracker.models import NCR, QuarantineDisposition
        from Tracker.services.qms.disposition import complete_disposition_resolution
        from Tracker.services.qms.ncr import decide_ncr, record_containment

        qa = users.get('qa_manager') or (users.get('qa_staff') or [None])[0]
        ncr = NCR.objects.filter(batch_execution=be, state='OPEN').first()
        if qa is None or ncr is None:
            return
        QuarantineDisposition.objects.filter(ncr=ncr).update(assigned_to=qa)
        record_containment(ncr, user=qa, action="Load held at Wash; bodies checked for residue.")
        decided = decide_ncr(
            ncr, disposition_type='USE_AS_IS', authorized_by=qa,
            notes="Bath ran 71 °C against a 65 °C limit. Residue check clean; load accepted.",
            customer_approval={'reference': 'ENG-CONC-0038'},
        )
        for disp in decided:
            complete_disposition_resolution(disp, qa)
        QuarantineDisposition.objects.filter(ncr=ncr).update(
            created_at=when,
            decision_authorized_at=when + timedelta(hours=3),
            resolution_completed_at=when + timedelta(hours=3, minutes=10),
        )
        NCR.objects.filter(pk=ncr.pk).update(
            created_at=when, containment_completed_at=when + timedelta(minutes=40),
            closed_at=when + timedelta(hours=3, minutes=10))
