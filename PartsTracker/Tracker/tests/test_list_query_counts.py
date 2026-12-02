"""List endpoints cost a fixed number of queries, not one batch per row (slow-page
review, 2026-12-02).

Nested serializers read model properties — a step's gate flags, an edge's step names —
that each ran their own query unless the viewset prefetched what they walk. A list page
then cost queries in proportion to its rows. Each test here counts one list request,
grows the data, counts again, and expects the same number.
"""
import os

from django.db import connection
from django.test.utils import CaptureQueriesContext

from Tracker.models import PartTypes, ProcessStatus, ProcessStep, Processes, Steps
from Tracker.models.mes_lite import StepEdge
from Tracker.services.mes.step_gates import floor_rows
from Tracker.tests.base import TenantTestCase


class _CountMixin:
    def _count(self, url):
        # The first request also fills per-user caches (permissions); count a warm one.
        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content[:300])
        if os.environ.get('DUMP_SQL'):
            print('=== ' + url + f' ({len(ctx.captured_queries)})')
            for q in ctx.captured_queries:
                print('  ' + q['sql'][:160])
        return len(ctx.captured_queries)


class ProcessGraphQueryCountTests(_CountMixin, TenantTestCase):
    def setUp(self):
        super().setUp()
        self.grant_tenant_permissions(self.user_a, self.tenant_a,
                                      ['view_processes', 'view_steps', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        self.pt = PartTypes.objects.create(name='Injector', ID_prefix='INJ-')

    def _process(self, name, n_steps):
        from Tracker.services.mes.step_gates import set_step_gates
        process = Processes.objects.create(name=name, part_type=self.pt, status=ProcessStatus.APPROVED,
                                           approved_by=self.user_a)
        prev = None
        for i in range(n_steps):
            step = Steps.objects.create(name=f'{name} op {i}', part_type=self.pt)
            set_step_gates(step, floor_rows())
            ProcessStep.objects.create(process=process, step=step, order=i + 1, is_entry_point=i == 0)
            if prev:
                StepEdge.objects.create(process=process, from_step=prev, to_step=step)
            prev = step
        return process

    def test_the_processes_list_does_not_grow_with_steps_or_processes(self):
        self._process('Small', 2)
        small = self._count('/api/Processes/')
        self._process('Large', 6)
        self._process('Another', 4)
        self.assertEqual(self._count('/api/Processes/'), small)

    def test_a_process_with_steps_does_not_grow_with_its_steps(self):
        a = self._process('Two', 2)
        b = self._process('Seven', 7)
        self.assertEqual(self._count(f'/api/Processes_with_steps/{b.pk}/'),
                         self._count(f'/api/Processes_with_steps/{a.pk}/'))

    def test_the_steps_list_does_not_grow_with_steps(self):
        self._process('Two', 2)
        small = self._count('/api/Steps/')
        self._process('Eight', 8)
        self.assertEqual(self._count('/api/Steps/'), small)


class CapaListQueryCountTests(_CountMixin, TenantTestCase):
    def setUp(self):
        super().setUp()
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['view_capa', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        self._n = 0

    def _capa(self, tasks):
        from Tracker.models import CAPA, CapaTasks, CapaTaskType, RcaRecord
        self._n += 1
        capa = CAPA.objects.create(
            tenant=self.tenant_a, capa_number=f'CAPA-Q-{self._n}', capa_type='CORRECTIVE',
            severity='MINOR', problem_statement='Fixture', assigned_to=self.user_a)
        for i in range(tasks):
            CapaTasks.objects.create(tenant=self.tenant_a, capa=capa, task_type=CapaTaskType.CORRECTIVE,
                                     description=f'task {i}', status='COMPLETED' if i % 2 else 'NOT_STARTED')
        RcaRecord.objects.create(tenant=self.tenant_a, capa=capa, rca_method='FIVE_WHYS',
                                 problem_description='desc', root_cause_summary='a cause',
                                 conducted_by=self.user_a)
        return capa

    def test_the_capa_list_does_not_grow_with_capas(self):
        self._capa(2)
        small = self._count('/api/CAPAs/')
        for _ in range(4):
            self._capa(3)
        self.assertEqual(self._count('/api/CAPAs/'), small)


    def test_a_task_lists_its_documents_attached_or_linked(self):
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import CapaTasks, DocumentLink, Documents
        capa = self._capa(2)
        first, second = CapaTasks.objects.filter(capa=capa).order_by('created_at')
        ct = ContentType.objects.get_for_model(CapaTasks)
        Documents.objects.create(file_name='photo.jpg', content_type=ct, object_id=str(first.pk))
        linked = Documents.objects.create(file_name='WI-9.pdf')
        DocumentLink.objects.create(document=linked, content_type=ct, object_id=str(first.pk))
        response = self.client.get('/api/CAPAs/')
        tasks = {t['id']: t for t in response.json()['results'][0]['tasks']}
        self.assertEqual(sorted(d['file_name'] for d in tasks[str(first.pk)]['documents_info']['items']),
                         ['WI-9.pdf', 'photo.jpg'])
        self.assertEqual(tasks[str(second.pk)]['documents_info'], {'count': 0, 'items': []})


class PartsListQueryCountTests(_CountMixin, TenantTestCase):
    def setUp(self):
        super().setUp()
        from Tracker.models import WorkOrder, WorkOrderStatus
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['view_parts', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        self.pt = PartTypes.objects.create(name='Nozzle', ID_prefix='NZ-')
        self.process = Processes.objects.create(name='Nozzle build', part_type=self.pt,
                                                status=ProcessStatus.APPROVED, approved_by=self.user_a)
        self.steps = []
        for i in range(3):
            step = Steps.objects.create(name=f'Op {i}', part_type=self.pt)
            ProcessStep.objects.create(process=self.process, step=step, order=i + 1, is_entry_point=i == 0)
            self.steps.append(step)
        self.wo = WorkOrder.objects.create(ERP_id='WO-Q', quantity=10, process=self.process,
                                           workorder_status=WorkOrderStatus.IN_PROGRESS)
        self._n = 0

    def _parts(self, n):
        from Tracker.models import Parts, QualityReports
        for _ in range(n):
            self._n += 1
            p = Parts.objects.create(ERP_id=f'NZ-{self._n}', part_type=self.pt, work_order=self.wo,
                                     step=self.steps[self._n % 3])
            QualityReports.objects.create(part=p, step=p.step, status='FAIL' if self._n % 2 else 'PASS')

    def test_the_parts_list_does_not_grow_with_parts(self):
        self._parts(2)
        small = self._count(f'/api/Parts/?work_order={self.wo.pk}&limit=500')
        self._parts(6)
        self.assertEqual(self._count(f'/api/Parts/?work_order={self.wo.pk}&limit=500'), small)


class QualityReportListQueryCountTests(_CountMixin, TenantTestCase):
    def setUp(self):
        super().setUp()
        from Tracker.models import MeasurementDefinition, Parts, WorkOrder, WorkOrderStatus
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['view_qualityreports', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        self.pt = PartTypes.objects.create(name='Valve', ID_prefix='VV-')
        process = Processes.objects.create(name='Valve build', part_type=self.pt,
                                           status=ProcessStatus.APPROVED, approved_by=self.user_a)
        self.step = Steps.objects.create(name='Leak test', part_type=self.pt)
        ProcessStep.objects.create(process=process, step=self.step, order=1, is_entry_point=True)
        self.wo = WorkOrder.objects.create(ERP_id='WO-V', quantity=10, process=process,
                                           workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.md = MeasurementDefinition.objects.create(step=self.step, label='Leak rate', type='NUMERIC')
        self._Parts = Parts
        self._n = 0

    def _reports(self, n):
        from Tracker.models import MeasurementResult, QualityReports
        for _ in range(n):
            self._n += 1
            part = self._Parts.objects.create(ERP_id=f'VV-{self._n}', part_type=self.pt,
                                              work_order=self.wo, step=self.step)
            qr = QualityReports.objects.create(part=part, step=self.step, status='PASS',
                                               detected_by=self.user_a)
            for _ in range(3):
                MeasurementResult.objects.create(report=qr, definition=self.md, value_numeric=1.0,
                                                 is_within_spec=True, created_by=self.user_a)

    def test_the_quality_report_list_does_not_grow_with_reports(self):
        self._reports(2)
        small = self._count('/api/QualityReports/?limit=100')
        self._reports(6)
        self.assertEqual(self._count('/api/QualityReports/?limit=100'), small)


class DispositionListQueryCountTests(_CountMixin, TenantTestCase):
    def setUp(self):
        super().setUp()
        from Tracker.models import QualityErrorsList, WorkOrder, WorkOrderStatus
        self.grant_tenant_permissions(self.user_a, self.tenant_a,
                                      ['view_quarantinedisposition', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        self.pt = PartTypes.objects.create(name='Pump', ID_prefix='PM-')
        process = Processes.objects.create(name='Pump build', part_type=self.pt,
                                           status=ProcessStatus.APPROVED, approved_by=self.user_a)
        self.step = Steps.objects.create(name='Bore check', part_type=self.pt)
        ProcessStep.objects.create(process=process, step=self.step, order=1, is_entry_point=True)
        self.wo = WorkOrder.objects.create(ERP_id='WO-P', quantity=10, process=process,
                                           workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.defect = QualityErrorsList.objects.create(error_name='Bore oversize', part_type=self.pt)
        self._n = 0

    def _dispositions(self, n):
        from Tracker.models import NCR, Parts, QualityReports, QuarantineDisposition
        for _ in range(n):
            self._n += 1
            part = Parts.objects.create(ERP_id=f'PM-{self._n}', part_type=self.pt, work_order=self.wo,
                                        step=self.step)
            qr = QualityReports.objects.create(part=part, step=self.step, status='FAIL',
                                               detected_by=self.user_a)
            qr.errors.add(self.defect)
            ncr = NCR.objects.create(description=f'Bore oversize {self._n}')
            d = QuarantineDisposition.objects.create(ncr=ncr, part=part, step=self.step,
                                                     assigned_to=self.user_a)
            d.quality_reports.add(qr)

    def test_the_disposition_list_does_not_grow_with_dispositions(self):
        self._dispositions(2)
        small = self._count('/api/QuarantineDispositions/?limit=200')
        self._dispositions(6)
        self.assertEqual(self._count('/api/QuarantineDispositions/?limit=200'), small)

    def test_needs_you_does_not_grow_with_the_records_it_lists(self):
        """Every page's shell asks for it; each item carries its full record."""
        self._dispositions(2)
        small = self._count('/api/NeedsYou/?limit=8')
        self._dispositions(4)
        self.assertEqual(self._count('/api/NeedsYou/?limit=8'), small)

    def test_part_in_answers_several_parts_open_dispositions_at_once(self):
        """The quarantine list's one request for its rows (usePartOpenDisposition)."""
        from Tracker.models import QuarantineDisposition
        from Tracker.models import Parts
        self._dispositions(3)
        first, _second, third = Parts.objects.filter(work_order=self.wo).order_by('ERP_id')
        # A FAIL report can raise its own disposition too, so close every one of the
        # third part's, without the close path's side effects.
        QuarantineDisposition.objects.filter(part=third).update(current_state='CLOSED')
        response = self.client.get('/api/QuarantineDispositions/', {
            'part__in': [str(first.pk), str(third.pk)],
            'current_state__in': ['OPEN', 'IN_PROGRESS'], 'limit': 1000})
        self.assertEqual(response.status_code, 200)
        rows = response.json()['results']
        self.assertTrue(rows)
        self.assertEqual({r['part'] for r in rows}, {str(first.pk)})


class AccessListQueryCountTests(_CountMixin, TenantTestCase):
    def setUp(self):
        super().setUp()
        self.grant_tenant_permissions(self.user_a, self.tenant_a,
                                      ['view_user', 'view_tenantgroup', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        self._n = 0

    def _people(self, n):
        from django.contrib.auth import get_user_model
        for _ in range(n):
            self._n += 1
            user = get_user_model().objects.create_user(
                username=f'person{self._n}', email=f'p{self._n}@tenant-a.com', password='x',
                tenant=self.tenant_a)
            self.grant_tenant_permissions(user, self.tenant_a, ['view_parts'])

    def test_the_group_list_does_not_grow_with_groups(self):
        self._people(2)
        small = self._count('/api/TenantGroups/')
        self._people(6)
        self.assertEqual(self._count('/api/TenantGroups/'), small)

    def test_the_user_list_does_not_grow_with_users(self):
        self._people(2)
        small = self._count('/api/User/')
        self._people(6)
        self.assertEqual(self._count('/api/User/'), small)


class OperatorHomeQueryCountTests(_CountMixin, TenantTestCase):
    """The floor's landing page: the work queue, my in-flight work, the work centers
    (b7 timing: each over 2 s)."""

    def setUp(self):
        super().setUp()
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_steps', 'view_workorder', 'view_stepexecution', 'view_workcenter', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        self.pt = PartTypes.objects.create(name='Injector', ID_prefix='INJ-')
        self.process = Processes.objects.create(name='Injector build', part_type=self.pt,
                                                status=ProcessStatus.APPROVED, approved_by=self.user_a)
        self.steps = []
        for i in range(3):
            step = Steps.objects.create(name=f'Op {i}', part_type=self.pt)
            ProcessStep.objects.create(process=self.process, step=step, order=i + 1, is_entry_point=i == 0)
            self.steps.append(step)
        self._n = 0

    def _work_orders(self, n):
        from Tracker.models import Parts, StepExecution, WorkOrder, WorkOrderStatus
        for _ in range(n):
            self._n += 1
            wo = WorkOrder.objects.create(ERP_id=f'WO-H{self._n}', quantity=3, process=self.process,
                                          workorder_status=WorkOrderStatus.IN_PROGRESS)
            for j, step in enumerate(self.steps):
                part = Parts.objects.create(ERP_id=f'INJ-{self._n}-{j}', part_type=self.pt,
                                            work_order=wo, step=step)
                if j == 0:
                    StepExecution.objects.create(part=part, step=step, status='IN_PROGRESS',
                                                 assigned_to=self.user_a)

    def _work_centers(self, n):
        from Tracker.models import Equipments, WorkCenter
        for _ in range(n):
            self._n += 1
            wc = WorkCenter.objects.create(name=f'Cell {self._n}', code=f'C{self._n}')
            wc.equipment.set([Equipments.objects.create(name=f'Bench {self._n}-{k}') for k in range(2)])

    def test_the_work_queue_does_not_grow_with_work_orders(self):
        self._work_orders(2)
        small = self._count('/api/WorkQueue/?kind=PRODUCTION&limit=20')
        self._work_orders(5)
        self.assertEqual(self._count('/api/WorkQueue/?kind=PRODUCTION&limit=20'), small)

    def test_in_flight_does_not_grow_with_my_open_work(self):
        self._work_orders(2)
        small = self._count('/api/StepExecutions/in-flight/')
        self._work_orders(5)
        self.assertEqual(self._count('/api/StepExecutions/in-flight/'), small)

    def test_the_work_center_list_does_not_grow_with_work_centers(self):
        self._work_centers(2)
        small = self._count('/api/WorkCenters/?limit=500')
        self._work_centers(6)
        self.assertEqual(self._count('/api/WorkCenters/?limit=500'), small)
