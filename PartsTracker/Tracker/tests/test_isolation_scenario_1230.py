"""Isolation, end to end: two tenants run the same small flow (order, plan, start,
inspect, ship), each for two customers with a portal user apiece.

After EVERY stage, for EVERY list and detail endpoint the API router registers (the
router enumerated, not a hand list), every user — each tenant's internal user and each
portal user — sees only their own tenant's rows, and a portal user only their own
customer's: no row's id from the other tenant or the other customer comes back, the
orders, jobs and units lists return exactly the caller's own, and the other side's
detail URLs answer 403 or 404. An endpoint left out of the check is listed in EXCLUDED
with why.
"""
from django.contrib.auth.models import Permission
from django.utils import timezone

from Tracker.models import (
    Companies, OrderLine, Orders, OrdersStatus, Parts, PartsStatus, PartTypes, Processes, ProcessStatus,
    ProcessStep, StepExecution, Steps, TenantGroup, WorkOrder,
)
from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context

# Endpoints not checked, each with why. Anything that 400s on a bare list and isn't here
# fails the test, so the list stays honest.
EXCLUDED: dict = {}

# Lists that need parameters to answer: given them, they're checked like any other.
LIST_PARAMS = {
    'Receipts': lambda: {'start': str(timezone.localdate() - timezone.timedelta(days=30)),
                         'end': str(timezone.localdate() + timezone.timedelta(days=1))},
}
# Custom GET list actions ("Prefix.url_path") that need parameters to answer — given the
# OTHER side's records (`f`: its job, unit, visit, order, part type, process, step,
# company), so each is a probe across the boundary: it must refuse or name nothing foreign.
ACTION_PARAMS: dict = {
    'StepExecutions.duration_stats': lambda f: {'process': f['proc']},
    'StepExecutions.wip_summary': lambda f: {'process': f['proc']},
    'StepExecutions.wip_at_step': lambda f: {'step': f['step']},
    'StepExecutions.part_step_history': lambda f: {'part': f['part'], 'step': f['step']},
    'SupplierQualifications.status': lambda f: {'part_type': f['pt'], 'supplier': f['company']},
    'PartApprovals.status': lambda f: {'part_type': f['pt'], 'supplier': f['company']},
    'FPIRecords.check-status': lambda f: {'part': f['part'], 'step': f['step'], 'work_order': f['wo']},
    'StepExecutionMeasurements.check-compliance': lambda f: {'step_execution': f['se']},
    'StepExecutionMeasurements.required': lambda f: {'step_execution': f['se']},
    'ai/search.keyword_search': lambda f: {'q': 'Iso', 'limit': 50},
    'spc.dimensional-results': lambda f: {'work_order_id': f['wo']},
    'MaterialLots.receipts-export': lambda f: {'start': str(timezone.localdate() - timezone.timedelta(days=30)),
                                              'end': str(timezone.localdate() + timezone.timedelta(days=1))},
    'CycleCounts.item-status': lambda f: {'part_type': f['pt']},
    'LifeTracking.for_object': lambda f: {'content_type': f['ct'], 'object_id': f['order']},
    'Schedules.capable-to-promise': lambda f: {'part_type': f['pt'], 'quantity': 1,
                                               'target_date': str(timezone.localdate() + timezone.timedelta(days=30))},
    'TrainingRequirements.for-process': lambda f: {'process_id': f['proc']},
    'TrainingRequirements.for-step': lambda f: {'step_id': f['step']},
}
ACTION_PARAMS.update({
    'spc.capability': lambda f: {'measurement_id': f['meas']},
    'spc.data': lambda f: {'measurement_id': f['meas']},
    'spc-baselines.active': lambda f: {'measurement_id': f['meas']},
    'CalibrationRecords.for-equipment': lambda f: {'equipment_id': f['equip']},
})
# Endpoints read per record rather than listed: probed with the other side's order —
# refused, or nothing returned.
PER_RECORD = {
    'RecordEdits': lambda ct, oid: {'content_type': ct, 'object_id': oid},
    'scope': lambda ct, oid: {'root': f"orders:{oid}", 'include': 'documents'},
}

# Lists whose rows a portal user must see exactly their own of (count and identity).
EXACT_FOR_PORTAL = {'TrackerOrders': Orders, 'WorkOrders': WorkOrder, 'Parts': Parts}


class IsolationScenarioTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.services.core.user import add_user_to_tenant_group
        self.failures = []
        self.sides = {}   # tenant id -> {'internal': user, 'customers': [(company, portal, order)]}
        view_all = list(Permission.objects.filter(content_type__app_label='Tracker',
                                                  codename__startswith='view_').values_list('codename', flat=True))
        for tenant, internal in ((self.tenant_a, self.user_a), (self.tenant_b, self.user_b)):
            self.grant_tenant_permissions(internal, tenant, view_all + ['full_tenant_access'])
            with tenant_context(tenant.id):
                customers = []
                for n in (1, 2):
                    company = Companies.objects.create(tenant=tenant, name=f"{tenant.slug} cust {n}", is_customer=True)
                    portal = self._portal(tenant, f"{tenant.slug}-portal{n}")
                    group = TenantGroup.objects.filter(tenant=tenant, preset_key='customer').first()
                    if group is not None:
                        add_user_to_tenant_group(portal, group, tenant=tenant)
                    customers.append({'company': company, 'portal': portal})
                self.sides[tenant.id] = {'tenant': tenant, 'internal': internal, 'customers': customers}
                # The tenant's route, shared by both customers: made here, so it's nobody's
                # flow (made during the first customer's flow, it read as that customer's).
                pt = PartTypes.objects.create(tenant=tenant, name=f"Iso {tenant.slug}", ID_prefix="I")
                proc = Processes.objects.create(tenant=tenant, name=f"IsoP {tenant.slug}", part_type=pt,
                                                status=ProcessStatus.APPROVED, is_current_version=True)
                build = Steps.objects.create(tenant=tenant, name=f"IsoBuild {tenant.slug}", part_type=pt)
                ship = Steps.objects.create(tenant=tenant, name=f"IsoShip {tenant.slug}", part_type=pt,
                                            step_type="TERMINAL", is_terminal=True, terminal_status="SHIPPED")
                ProcessStep.objects.create(process=proc, step=build, order=1, is_entry_point=True)
                ProcessStep.objects.create(process=proc, step=ship, order=2)
                self._routes = getattr(self, '_routes', {})
                self._routes[tenant.id] = (pt, proc, build, ship)
                # A characteristic measured at the build step (SPC reads it), and a gauge
                # with a calibration record (used at the start) — real data paths probed
                # across the boundary like the rest.
                from Tracker.models import CalibrationRecord, Equipments, MeasurementDefinition
                self._meas = getattr(self, '_meas', {})
                self._meas[tenant.id] = MeasurementDefinition.objects.create(
                    tenant=tenant, step=build, label=f"Bore {tenant.slug}", type="NUMERIC",
                    nominal=10, upper_tol=0.05, lower_tol=0.05)
                self._gauge = getattr(self, '_gauge', {})
                self._gauge[tenant.id] = Equipments.objects.create(tenant=tenant, name=f"Gauge {tenant.slug}",
                                                                   serial_number=f"G-{tenant.slug}")
                CalibrationRecord.objects.create(tenant=tenant, equipment=self._gauge[tenant.id],
                                                 calibration_date=timezone.localdate(),
                                                 due_date=timezone.localdate() + timezone.timedelta(days=180),
                                                 result='PASS')
        self.created = {}   # (tenant id, customer index) -> {model label: {ids}}

    def _portal(self, tenant, name):
        from django.contrib.auth import get_user_model
        from Tracker.models import TenantMembership
        user = get_user_model().objects.create_user(username=name, email=f"{name}@iso.test", password="x-Long-Pass-1",
                                                    tenant=tenant, user_type='PORTAL')
        TenantMembership.objects.update_or_create(user=user, tenant=tenant,
                                                  defaults={"status": TenantMembership.Status.ACTIVE})
        return user

    # --- the flow, recorded per customer ------------------------------------------

    def _models(self):
        from PartsTrackerApp.urls import router
        out = {}
        for prefix, viewset, _basename in router.registry:
            qs = getattr(viewset, 'queryset', None)
            if qs is not None:
                out[prefix] = qs.model
        return out

    def _snapshot(self):
        snap = {}
        for prefix, model in self._models().items():
            mgr = getattr(model, 'unscoped', model._base_manager)
            try:
                snap[prefix] = set(mgr.values_list('pk', flat=True))
            except Exception:
                continue
        return snap

    def _as_customer(self, tenant_id, idx, fn):
        """Run `fn` for one customer and record the rows it created, by endpoint."""
        before = self._snapshot()
        with tenant_context(tenant_id):
            fn(self.sides[tenant_id], self.sides[tenant_id]['customers'][idx])
        after = self._snapshot()
        mine = self.created.setdefault((tenant_id, idx), {})
        for prefix, ids in after.items():
            mine.setdefault(prefix, set()).update(ids - before.get(prefix, set()))

    def _stage(self, name, fn):
        for tenant_id in self.sides:
            for idx in (0, 1):
                self._as_customer(tenant_id, idx, fn)
        self._check(name)

    # --- the invariant -----------------------------------------------------------------

    def _soft(self, stage, ok, msg):
        if not ok:
            self.failures.append(f"{stage}: {msg}")

    def _probe(self, other_tenant, foreign):
        """The other side's records, for the actions that read one by parameter: the other
        tenant's route and company, and a foreign job, unit, visit and order (None before
        the flow has made them)."""
        from django.contrib.contenttypes.models import ContentType
        pt, proc, build, _ship = self._routes[other_tenant]
        def one(prefix):
            ids = sorted(str(x) for x in foreign.get(prefix, set()))
            return ids[0] if ids else None
        return {'pt': str(pt.id), 'proc': str(proc.id), 'step': str(build.id),
                'company': str(self.sides[other_tenant]['customers'][0]['company'].id),
                'wo': one('WorkOrders'), 'part': one('Parts'), 'se': one('StepExecutions'),
                'order': one('TrackerOrders'), 'ct': ContentType.objects.get_for_model(Orders).id,
                'meas': str(self._meas[other_tenant].id), 'equip': str(self._gauge[other_tenant].id)}

    def _check_actions(self, stage, who, prefix, viewset, foreign, unexplained_400, probe=None) -> int:
        """A viewset's custom GET actions: a list action must name no foreign row anywhere
        in its body; a detail action on a foreign row must refuse. Returns how many list
        actions answered 200 (the not-vacuous guard)."""
        answered = 0
        get_actions = getattr(viewset, 'get_extra_actions', None)
        for act in (get_actions() if get_actions else []):
            if 'get' not in getattr(act, 'mapping', {}):
                continue
            path = act.url_path
            key = f"{prefix}.{path}"
            if key in EXCLUDED:
                continue
            if act.detail:
                for fid in list(foreign.get(prefix, set()))[:1]:
                    d = self.client.get(f"/api/{prefix}/{fid}/{path}/")
                    self._soft(stage, d.status_code in (400, 403, 404, 405) or not self._foreign_in_body(d, foreign),
                               f"{who} GET {prefix}/<foreign>/{path}/ -> {d.status_code}")
                continue
            params = ACTION_PARAMS[key](probe) if key in ACTION_PARAMS and probe else {}
            if any(v is None for v in params.values()):
                continue   # the record it probes with isn't made yet at this stage
            a = self.client.get(f"/api/{prefix}/{path}/", params)
            if a.status_code == 400:
                unexplained_400.append(key)
                continue
            if a.status_code != 200:
                continue
            answered += 1
            named = self._foreign_in_body(a, foreign)
            self._soft(stage, not named, f"{who} GET {prefix}/{path}/: names {len(named)} foreign row(s)")
        return answered

    def _foreign_in_body(self, resp, foreign) -> set:
        """Foreign rows' ids anywhere in a response body, nested ones too (uuid keys only:
        a bare integer would match by accident)."""
        text = resp.content.decode('utf-8', 'ignore')
        return {str(x) for ids in foreign.values() for x in ids if len(str(x)) >= 32 and str(x) in text}

    def _rows(self, resp):
        body = resp.json()
        if isinstance(body, dict):
            body = body.get('results', body.get('rows', []))
        return [r for r in body if isinstance(r, dict)] if isinstance(body, list) else []

    def _check(self, stage):
        from PartsTrackerApp.urls import router
        unexplained_400 = []
        for tenant_id, side in self.sides.items():
            other_tenant = next(t for t in self.sides if t != tenant_id)
            users = [('internal', side['internal'], None)] + [
                (f"portal{i + 1}", c['portal'], i) for i, c in enumerate(side['customers'])]
            for who, user, idx in users:
                self.authenticate_as(user, side['tenant'])
                # Rows this caller must never see: the other tenant's, and for a portal user
                # the other customer's.
                foreign: dict = {}
                for i in (0, 1):
                    for prefix, ids in self.created.get((other_tenant, i), {}).items():
                        foreign.setdefault(prefix, set()).update(ids)
                if idx is not None:
                    for prefix, ids in self.created.get((tenant_id, 1 - idx), {}).items():
                        foreign.setdefault(prefix, set()).update(ids)
                compared = 0   # endpoints that returned rows to check (the not-vacuous guard)
                actions_checked = 0
                probe = self._probe(other_tenant, foreign)
                foreign_orders = sorted(str(x) for x in foreign.get('TrackerOrders', set()))
                for prefix, viewset, _b in router.registry:
                    # Its custom GET actions first, whatever its list answers (84b's leak
                    # was one: WorkOrders release_queue).
                    actions_checked += self._check_actions(stage, f"{who}@{side['tenant'].slug}", prefix, viewset,
                                                           foreign, unexplained_400, probe)
                    if prefix in EXCLUDED or not hasattr(viewset, 'list'):
                        continue
                    if prefix in PER_RECORD:
                        from django.contrib.contenttypes.models import ContentType
                        ct = ContentType.objects.get_for_model(Orders).id
                        for oid in foreign_orders[:1]:
                            p = self.client.get(f"/api/{prefix}/", PER_RECORD[prefix](ct, oid))
                            got = self._rows(p) if p.status_code == 200 else []
                            self._soft(stage, p.status_code in (400, 403, 404) or not got,
                                       f"{who}@{side['tenant'].slug} GET {prefix} for a foreign order -> "
                                       f"{p.status_code} with {len(got)} row(s)")
                        continue
                    params = {'limit': 1000, **(LIST_PARAMS[prefix]() if prefix in LIST_PARAMS else {})}
                    r = self.client.get(f"/api/{prefix}/", params)
                    if r.status_code == 400:
                        unexplained_400.append(prefix)
                        continue
                    if idx is not None and prefix in EXACT_FOR_PORTAL:
                        # A portal user reads their own orders, jobs and units: refused here,
                        # the exact-count check below would never run.
                        self._soft(stage, r.status_code == 200,
                                   f"{who}@{side['tenant'].slug} GET {prefix} -> {r.status_code}, "
                                   f"not their own rows")
                    if r.status_code != 200:
                        continue   # refused or not found: nothing leaked
                    ids = {str(row.get('id')) for row in self._rows(r) if row.get('id') is not None}
                    compared += bool(ids)
                    # Any row of another tenant, whoever made it (set-up rows included).
                    model = getattr(getattr(viewset, 'queryset', None), 'model', None)
                    if model is not None and ids and any(f.name == 'tenant' for f in model._meta.fields):
                        mgr = getattr(model, 'unscoped', model._base_manager)
                        try:
                            # Global rows (no tenant: system templates, reference data) are everyone's.
                            other = (mgr.filter(pk__in=list(ids), tenant__isnull=False)
                                     .exclude(tenant_id=tenant_id).count())
                        except Exception:
                            other = 0   # ids that aren't this model's keys (a projection)
                        self._soft(stage, other == 0, f"{who}@{side['tenant'].slug} GET {prefix}: "
                                                      f"{other} row(s) of another tenant")
                    leaked = ids & {str(x) for x in foreign.get(prefix, set())}
                    self._soft(stage, not leaked, f"{who}@{side['tenant'].slug} GET {prefix}: "
                                                  f"{len(leaked)} foreign row(s)")
                    if idx is not None and prefix in EXACT_FOR_PORTAL:
                        own = {str(x) for x in self.created.get((tenant_id, idx), {}).get(prefix, set())}
                        self._soft(stage, ids == own, f"{who}@{side['tenant'].slug} GET {prefix}: "
                                                      f"{len(ids)} rows, own {len(own)}")
                    # The other side's detail URLs refuse.
                    for fid in list(foreign.get(prefix, set()))[:1]:
                        d = self.client.get(f"/api/{prefix}/{fid}/")
                        self._soft(stage, d.status_code in (403, 404),
                                   f"{who}@{side['tenant'].slug} GET {prefix}/<foreign>/ -> {d.status_code}")
                # Not vacuous: an internal user reads a good many lists with rows in them, a
                # portal user at least their own orders.
                floor = 10 if idx is None else 1   # this small flow fills 13–19 lists
                self._soft(stage, compared >= floor,
                           f"{who}@{side['tenant'].slug}: only {compared} list(s) returned rows to check")
                self._soft(stage, actions_checked >= (20 if idx is None else 1),
                           f"{who}@{side['tenant'].slug}: only {actions_checked} GET action(s) answered to check")
        self._soft(stage, not unexplained_400,
                   f"list endpoints answering 400 with no reason in EXCLUDED: {sorted(set(unexplained_400))}")

    # --- the scenario --------------------------------------------------------------------

    def test_every_user_sees_only_their_own(self):
        import traceback
        try:
            self._scenario()
        except Exception as e:   # a stage that can't go on: reported with what came before it
            where = traceback.extract_tb(e.__traceback__)
            line = next((fr.lineno for fr in reversed(where) if fr.filename == __file__), None)
            self.failures.append(f"STOPPED at line {line}: {type(e).__name__}: {e}")
        self.assertFalse(self.failures, "\n" + "\n".join(self.failures[:60])
                         + (f"\n… and {len(self.failures) - 60} more" if len(self.failures) > 60 else ""))

    def _scenario(self):
        def order(side, cust):
            t = side['tenant']
            pt = self._routes[t.id][0]
            cust['order'] = Orders.objects.create(tenant=t, name=f"{cust['company'].name} order", company=cust['company'],
                                                  customer=cust['portal'], order_status=OrdersStatus.PENDING)
            cust['line'] = OrderLine.objects.create(tenant=t, order=cust['order'], line_number=1, part_type=pt,
                                                    quantity=1, due_date=timezone.localdate())

        def plan(side, cust):
            from Tracker.services.mes.order_line import plan_order_line
            cust['wo'] = plan_order_line(cust['line'], user=side['internal'])

        def start(side, cust):
            from Tracker.services.mes.work_order import mark_started
            part = Parts.objects.get(work_order=cust['wo'])
            se = StepExecution.objects.create(tenant=side['tenant'], part=part, step=part.step, visit_number=1,
                                              status="IN_PROGRESS", started_at=timezone.now(),
                                              assigned_to=side['internal'])
            # On the tenant's gauge.
            from Tracker.models.qms import EquipmentRole, StepExecutionEquipment
            StepExecutionEquipment.objects.create(step_execution=se, equipment=self._gauge[side['tenant'].id],
                                                  role=EquipmentRole.GAUGE if hasattr(EquipmentRole, 'GAUGE')
                                                  else EquipmentRole.PRODUCTION)
            Parts.objects.filter(pk=part.pk).update(part_status=PartsStatus.IN_PROGRESS)
            mark_started(cust['wo'])

        def inspect(side, cust):
            from Tracker.models import QualityReports
            part = Parts.objects.get(work_order=cust['wo'])
            report = QualityReports.objects.create(tenant=side['tenant'], part=part, step=part.step, status="PASS",
                                                   detected_by=side['internal'])
            from Tracker.models import MeasurementResult
            MeasurementResult.objects.create(tenant=side['tenant'], report=report,
                                             definition=self._meas[side['tenant'].id], value_numeric=10.01,
                                             is_within_spec=True, created_by=side['internal'])

        def ship(side, cust):
            from Tracker.services.mes.parts import advance_part_step
            from Tracker.services.mes.shipping import ship as do_ship
            part = Parts.objects.get(work_order=cust['wo'])
            advance_part_step(part, operator=side['internal'], skip_gate_check=True)
            part.refresh_from_db()
            do_ship(tenant=side['tenant'], user=side['internal'], parts=[part], customer=cust['company'],
                    order=cust['order'])

        for name, fn in (("1 order", order), ("2 plan", plan), ("3 start", start),
                         ("4 inspect", inspect), ("5 ship", ship)):
            self._stage(name, fn)
