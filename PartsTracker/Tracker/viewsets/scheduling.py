# viewsets/scheduling.py - CP-SAT scheduling API (Phase 4)
"""
ViewSets for the scheduler:
- ScheduleViewSet: run the solver / operator dispatch, read the active schedule.
- ScheduledTaskViewSet: read the scheduled tasks (Gantt rows) + pin/unpin.

Both solve and dispatch run synchronously with a modest time cap — fine for dev and
small tenants; moving them to Celery tasks (nightly beat + an async trigger) is the
follow-on for large solves. Gating reuses the model-permission system: solve creates a
ScheduleResult (POST -> add_scheduleresult); dispatch and pin mutate tasks
(change_scheduledtask) and are CRUD-exempt so POST doesn't demand add.
"""
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter, extend_schema, inline_serializer,
)
from rest_framework import parsers, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response

from django.core.exceptions import ValidationError as DjangoValidationError
from Tracker.models import LaborCalendarBlock, OvertimeWindow, PlantCalendarException, VolumeForecast
from Tracker.models.scheduling import (
    Fixture, OptimizationConfig, ScheduledTask, ScheduleResult,
)
from Tracker.serializers.scheduling import (
    BatchMembershipRequestSerializer, BulkReassignMachineRequestSerializer,
    BulkReassignOperatorRequestSerializer, ExplodeWorkOrderInputSerializer,
    FixtureSerializer, LaborCalendarBlockSerializer, MoveBatchRequestSerializer,
    MoveRequestSerializer, OptimizationConfigSerializer, OvertimeWindowSerializer,
    PinBatchRequestSerializer, PinRequestSerializer, PlanWorkOrderInputSerializer,
    PlantCalendarExceptionSerializer, ReassignMachineRequestSerializer,
    ReassignOperatorRequestSerializer, ScheduledTaskSerializer, ScheduleResultSerializer,
)
from Tracker.services.scheduling.manual_move import (
    MoveRejected, move_batch, move_task, pin_batch,
)
from Tracker.services.scheduling.scenario import (
    commit_draft, compare_draft, discard_draft,
)
from Tracker.tasks import queue_dispatch, queue_solve
from Tracker.services.scheduling.run_status import (
    activity_refusal, current_run, mark_finished, mark_started,
)
from Tracker.services.core.tenant_membership import active_member_q
from .base import TenantScopedMixin
from Tracker.serializers.csv_import import create_import_serializer_for_model
from .core import ListMetadataMixin
from .mixins import CSVImportMixin, DataExportMixin

# Solve/dispatch run to the planner's Scheduling settings (`solver_time_limit_seconds`,
# `relative_gap_limit`); CP-SAT returns best-so-far when the limit elapses. Queued via
# `tasks.queue_solve` / `queue_dispatch`, which set Celery's limits from the same.


def _int_param(request, name: str, default: int, lo: int, hi: int) -> int:
    """Clamped integer query param — a bad value falls back rather than 500s."""
    try:
        return max(lo, min(hi, int(request.query_params.get(name, default))))
    except (TypeError, ValueError):
        return default



def _not_on_crew(operator, tenant) -> str | None:
    """Why `operator` can't be given scheduled work, or None. Work goes to the crew
    dispatch schedules from — active shop-floor operators rostered to a shift — never
    to a customer contact or office staff, whatever a step's (absent) training
    requirement would allow."""
    from Tracker.services.scheduling.data import get_dispatchable_operators
    if operator.id in {o.user_id for o in get_dispatchable_operators(tenant)}:
        return None
    return (f"{operator.get_full_name() or operator.username} isn't on the crew — only "
            "active shop-floor operators rostered to a shift can be assigned work.")

HOURS_RANGE_PARAMS = [
    OpenApiParameter('start', OpenApiTypes.DATE, description="Range start (inclusive). Default: 7 days ago."),
    OpenApiParameter('end', OpenApiTypes.DATE, description="Range end (inclusive). Default: today."),
]


class ScheduleViewSet(TenantScopedMixin, viewsets.GenericViewSet):
    """Run the solver / dispatch and read the active schedule."""
    queryset = ScheduleResult.unscoped.all()
    serializer_class = ScheduleResultSerializer
    action_permissions = {
        'run_dispatch': ['change_scheduledtask'],
        'commit': ['add_scheduleresult'],
        'discard': ['add_scheduleresult'],
        # Undoing a commit is the same authority as making it.
        'restore_previous': ['add_scheduleresult'],
        # NOTE: 'config' is deliberately absent — it serves GET (anyone with
        # view_optimizationconfig, i.e. all staff) and PATCH (planner) from one
        # action, so the PATCH gate is enforced inside the action body.
        'plan_work_order': ['add_workorder'],
        'explode_work_order': ['add_workorder'],
        # Undo writes task positions, so it is the same authority as making the edit
        # it reverses. `violations` is a read and needs no action gate.
        'undo': ['change_scheduledtask'],
        # Machine and operator names: staff who read schedules, not portal customers.
        'violations': ['view_scheduleresult'],
        # Every report is behind export_data (decision 10/27).
        'work_order_hours_export': ['export_data'],
        'material_outlook_export': ['export_data'],
    }
    crud_exempt_actions = {
        'run_dispatch', 'commit', 'discard', 'restore_previous', 'config', 'plan_work_order',
        'explode_work_order', 'undo', 'violations',
    }

    def _get_config(self):
        """The tenant's solver config, created with defaults on first access."""
        config, _ = OptimizationConfig.objects.get_or_create(tenant=self.tenant)
        return config

    @extend_schema(
        methods=['GET'], request=None, responses={200: OptimizationConfigSerializer})
    @extend_schema(
        methods=['PATCH'], request=OptimizationConfigSerializer,
        responses={200: OptimizationConfigSerializer})
    @action(detail=False, methods=['get', 'patch'])
    def config(self, request):
        """The tenant's solver knobs (time limit, fence zones, penalties, labor model).
        GET reads them (any staff viewer — the Gantt renders fences from them);
        PATCH updates the subset provided, gated on change_optimizationconfig
        (the scheduling settings dialog). Method-split gate lives here because
        action_permissions applies per action, not per HTTP method."""
        config = self._get_config()
        if request.method == 'PATCH':
            if not request.user.has_tenant_perm('change_optimizationconfig'):
                return Response(
                    {"detail": "You don't have permission to change the solver configuration."},
                    status=403)
            ser = OptimizationConfigSerializer(config, data=request.data, partial=True)
            ser.is_valid(raise_exception=True)
            ser.save()
            # The fence, horizon, release mode… shape the plan: the live one is out of
            # date until the next solve.
            from Tracker.services.scheduling.staleness import mark_active_schedule_stale
            mark_active_schedule_stale(self.tenant.id)
            return Response(ser.data)
        # Staff who read schedules, not a portal customer.
        if not request.user.has_tenant_perm('view_optimizationconfig'):
            return Response({"detail": "You don't have permission to view the scheduling settings."},
                            status=403)
        return Response(OptimizationConfigSerializer(config).data)

    @extend_schema(
        request=PlanWorkOrderInputSerializer,
        responses={201: OpenApiTypes.OBJECT, 400: OpenApiTypes.OBJECT},
    )
    @action(detail=False, methods=['post'], url_path='plan-work-order')
    def plan_work_order(self, request):
        """Add work: create a WO for a process and spawn its parts at the first step,
        so it schedules on the next Solve. The 'add work' half of Gantt planning."""
        from django.db import IntegrityError
        from Tracker.models import Processes
        from Tracker.services.mes.work_order import plan_work_order as plan_wo

        ser = PlanWorkOrderInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        process = Processes.objects.filter(pk=data['process']).first()
        if process is None:
            return Response({'detail': 'Unknown process.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            wo = plan_wo(
                tenant=self.tenant, process=process, user=request.user,
                quantity=data['quantity'], erp_id=(data.get('erp_id') or None),
                priority=data.get('priority'),
                expected_start=data.get('expected_start'),
                expected_completion=data.get('expected_completion'),
                apply_yield=True,  # New-WO quantity is GOOD parts wanted; gross up for scrap
            )
        except (ValueError, IntegrityError) as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {
                'id': str(wo.id), 'ERP_id': wo.ERP_id, 'quantity': wo.quantity,
                # BOM explosion ran in-line (auto): pegged component WOs created, plus
                # anything netted from stock, purchased (buy), or short.
                'explosion': getattr(wo, 'explosion_summary', None),
                # Yield gross-up: {target_good, started} when scrap inflated the count.
                'yield': getattr(wo, 'yield_summary', None),
            },
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(request=ExplodeWorkOrderInputSerializer, responses={200: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['post'], url_path='explode-work-order')
    def explode_work_order(self, request):
        """(Re)explode an existing work order's BOM into pegged in-house component WOs.
        `create=false` previews (top-level, no writes). Net-first: existing stock + already-
        pegged component WOs offset the requirement, so re-running is idempotent."""
        from Tracker.models import WorkOrder
        from Tracker.services.mes.bom_explosion import explode_work_order_tx
        ser = ExplodeWorkOrderInputSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        # tenant-safe: .objects auto-scopes to the request tenant.
        wo = WorkOrder.objects.filter(pk=ser.validated_data['work_order_id']).first()
        if wo is None:
            return Response({'detail': 'Unknown work order.'}, status=status.HTTP_404_NOT_FOUND)
        result = explode_work_order_tx(wo, user=request.user, create=ser.validated_data['create'])
        return Response(result.as_summary())

    @extend_schema(request=None, responses={200: ScheduleResultSerializer})
    @action(detail=False, methods=['get'])
    def current(self, request):
        """The live (committed) schedule's run metadata, or 404 if none exists yet."""
        sched = self.get_queryset().filter(is_active=True).order_by('-created_at').first()
        if sched is None:
            return Response({'detail': 'No active schedule.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(self.get_serializer(sched).data)

    @extend_schema(request=None, responses={200: ScheduleResultSerializer(allow_null=True)})
    @action(detail=False, methods=['get'])
    def draft(self, request):
        """The current what-if draft, or null when none is pending review. No draft is
        the usual state, not an error: a 404 logged a console error on every load of
        the schedule board (walk 2026-12-02)."""
        sched = self.get_queryset().filter(is_draft=True).order_by('-created_at').first()
        if sched is None:
            return Response(None)
        return Response(self.get_serializer(sched).data)

    @extend_schema(
        parameters=[OpenApiParameter('days', int, required=False,
                                     description="How far back, in days (default 7, max 31).")],
        responses={200: inline_serializer(name='AdherenceOp', many=True, fields={
            'id': serializers.UUIDField(),
            'state': serializers.ChoiceField(choices=['done', 'running', 'missed']),
            'judged': serializers.BooleanField(),
            'planned_start': serializers.DateTimeField(),
            'planned_end': serializers.DateTimeField(),
            'actual_start': serializers.DateTimeField(allow_null=True),
            'actual_end': serializers.DateTimeField(allow_null=True),
            'part_id': serializers.UUIDField(allow_null=True),
            'part_erp': serializers.CharField(allow_null=True),
            'work_order': serializers.CharField(allow_null=True),
            'step_name': serializers.CharField(allow_null=True),
            'machine_name': serializers.CharField(allow_null=True),
            'operator_name': serializers.CharField(allow_null=True),
            # A missed op whose start was refused: why (the refusal kept on the visit).
            'missed_cause': serializers.CharField(allow_null=True, required=False),
        })},
        description="Plan vs actual: every op started, running, or due-and-never-started in "
                    "the window, from every schedule that was live — each judged against the "
                    "plan as it stood when it started.",
    )
    @action(detail=False, methods=['get'], pagination_class=None)
    def adherence(self, request):
        from Tracker.services.scheduling.adherence import adherence_ops
        try:
            days = int(request.query_params.get('days', 7))
        except ValueError:
            return Response({'detail': 'days must be a whole number.'}, status=status.HTTP_400_BAD_REQUEST)
        return Response(adherence_ops(self.tenant, days=days))

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['get'])
    def compare(self, request):
        """Live vs draft: each schedule's summary plus how many tasks the draft moves."""
        return Response(compare_draft(self.tenant))

    @extend_schema(request=None, responses={200: ScheduleResultSerializer, 400: OpenApiTypes.OBJECT,
                                            404: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['post'])
    def commit(self, request):
        """Promote the draft to the live schedule, superseding the previous live one."""
        try:
            promoted = commit_draft(self.tenant)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        if promoted is None:
            return Response({'detail': 'No draft to commit.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(ScheduleResultSerializer(promoted).data)

    @extend_schema(
        request=inline_serializer(name='RestorePreviousInput', fields={'reason': serializers.CharField()}),
        responses={200: ScheduleResultSerializer, 400: OpenApiTypes.OBJECT},
        description="A what-if committed by mistake: the plan it replaced goes live again and "
                    "the committed one goes back to being a draft. One step back, with a reason.")
    @action(detail=False, methods=['post'], url_path='restore-previous')
    def restore_previous(self, request):
        from Tracker.services.scheduling.scenario import restore_previous
        try:
            restored = restore_previous(self.tenant, request.user, request.data.get('reason', ''))
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ScheduleResultSerializer(restored).data)

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['post'])
    def discard(self, request):
        """Throw the draft away, leaving the live schedule untouched."""
        return Response({'discarded': discard_draft(self.tenant)})

    @extend_schema(
        request=None,
        responses={200: inline_serializer(name='WorkingWindows', fields={
            'windows': serializers.ListField(child=inline_serializer(
                name='WorkingWindow', fields={
                    'start': serializers.DateTimeField(),
                    'end': serializers.DateTimeField(),
                })),
        })},
    )
    @action(detail=False, methods=['get'])
    def working_windows(self, request):
        """The tenant's working windows over the active schedule's horizon (shift
        calendar expanded to datetimes). The Gantt shades the complement — nights,
        weekends, non-shift hours. Empty list when no schedule or no shifts."""
        from Tracker.services.scheduling.calendars import get_working_windows
        sched = self.get_queryset().filter(is_active=True).order_by('-created_at').first()
        if sched is None:
            return Response({'windows': []})
        windows = get_working_windows(self.tenant, sched.horizon_start, sched.horizon_end)
        return Response({'windows': [{'start': s, 'end': e} for s, e in windows]})

    @extend_schema(request=None, responses={202: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['post'])
    def solve(self, request):
        """Kick off the Layer-1 machine solve in the background, replacing the live
        schedule. Returns a task id; poll `solve_status?task_id=`, then re-read `current`."""
        if (busy := activity_refusal(self._get_config())):
            return Response({"detail": busy, "code": "run_in_flight"}, status=status.HTTP_409_CONFLICT)
        task = queue_solve(self.tenant.id)
        mark_started(self._get_config(), task.id, 'solve')
        return Response({'task_id': task.id}, status=status.HTTP_202_ACCEPTED)

    @extend_schema(request=None, responses={202: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['post'], url_path='solve-draft')
    def solve_draft(self, request):
        """Kick off a what-if solve in the background that produces a *draft* — the live
        schedule is untouched. Returns a task id; poll `solve_status?task_id=`, then read
        `draft` / `compare` and `commit` or `discard`."""
        if (busy := activity_refusal(self._get_config())):
            return Response({"detail": busy, "code": "run_in_flight"}, status=status.HTTP_409_CONFLICT)
        task = queue_solve(self.tenant.id, draft=True)
        mark_started(self._get_config(), task.id, 'draft')
        return Response({'task_id': task.id}, status=status.HTTP_202_ACCEPTED)

    def _viewed_schedule(self, request):
        """The schedule the planner is looking at: `schedule` (a draft, in draft view),
        else the one in force. What the planner does in draft view acts on the draft —
        undo and violations read the active plan and missed every draft edit."""
        sid = request.query_params.get('schedule') or (request.data or {}).get('schedule')
        if sid:
            return self.get_queryset().filter(pk=sid).first()
        return self.get_queryset().filter(is_active=True).order_by('-created_at').first()

    @extend_schema(
        parameters=[OpenApiParameter('schedule', str, required=False,
                                     description="The schedule being viewed (a draft); default the one in force.")],
        responses={200: OpenApiTypes.OBJECT, 404: OpenApiTypes.OBJECT},
    )
    @action(detail=False, methods=['post'])
    def undo(self, request):
        """Reverse the most recent manual edit to the active schedule.

        Direct manipulation used to be self-reversing — drag a bar back and it was where
        it started. Rippling ends that: one drag can move a dozen downstream operations,
        and nobody restores twelve positions by hand. So the cascade and its undo ship
        together. The schedule stays stale afterwards: reversing a manual edit does not
        re-derive the plan any more than making one did.
        """
        from Tracker.services.scheduling.edits import NothingToUndo, undo_last

        from Tracker.services.scheduling.edits import edit_refusal
        sched = self._viewed_schedule(request)
        if sched is None:
            return Response({'detail': 'No active schedule.'},
                            status=status.HTTP_404_NOT_FOUND)
        if (reason := edit_refusal(sched)):
            return Response({'detail': reason, 'code': 'edit_refused'}, status=status.HTTP_409_CONFLICT)
        from Tracker.services.scheduling.manual_move import MoveRejected
        try:
            result = undo_last(sched, user=request.user)
        except NothingToUndo as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except MoveRejected as exc:   # it would put running or finished work elsewhere
            return Response({'detail': str(exc), 'code': 'edit_refused'}, status=status.HTTP_409_CONFLICT)
        return Response(result)

    @extend_schema(parameters=[OpenApiParameter('schedule', str, required=False,
                                               description="The schedule being viewed (a draft); default the one in force.")],
                   responses={200: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['get'])
    def violations(self, request):
        """Machine double-bookings in the active schedule.

        A manual move ripples along the ROUTE and deliberately leaves resource contention
        to CP-SAT — re-implementing no-overlap locally would duplicate the solver and
        drift from it. That division obliges us to show the overlap: a planner who pushed
        a job right and silently double-booked a machine has made a mess they cannot
        otherwise see until the next solve quietly undoes something they thought they had
        decided.
        """
        from Tracker.services.scheduling.violations import find_machine_overlaps

        sched = self._viewed_schedule(request)
        if sched is None:
            return Response({'overlaps': [], 'task_ids': []})
        overlaps = find_machine_overlaps(sched)
        ids = sorted({i for v in overlaps for i in v['tasks']})
        return Response({'overlaps': overlaps, 'task_ids': ids})

    @extend_schema(
        request=None,
        # Optional: omit it to ask what THIS TENANT has in flight, which is how a client
        # that didn't start the run finds out one is happening.
        parameters=[OpenApiParameter('task_id', str, required=False)],
        # Two shapes, chosen by whether task_id was supplied, with no field
        # common to both -- so every field is optional and the client narrows on
        # `task_id`/`running`. OpenApiTypes.OBJECT generated a bare {}, which is
        # why the polling hook had to read `(data as any)?.state`.
        responses={200: {
            'type': 'object',
            'properties': {
                # ?task_id=<id> -- polling one run
                'task_id': {'type': 'string'},
                'state': {'type': 'string'},
                'ready': {'type': 'boolean'},
                # Whatever the celery task returned; shape is the task's business.
                'result': {},
                'detail': {'type': 'string'},
                # no task_id -- what this tenant has in flight (current_run)
                'running': {'type': 'boolean'},
                'kind': {'type': 'string'},
                'last_state': {'type': 'string'},
                'stale': {'type': 'boolean'},
                'seconds_elapsed': {'type': 'integer'},
                'seconds_remaining': {'type': 'integer'},
                'limit_seconds': {'type': 'integer'},
            },
        }},
    )
    @action(detail=False, methods=['get'])
    def solve_status(self, request):
        """Poll a background solve/dispatch task. `state` is PENDING (queued/running),
        SUCCESS, or FAILURE; on SUCCESS `result` carries the task's return value."""
        from celery.result import AsyncResult
        config = self._get_config()
        task_id = request.query_params.get('task_id')
        if not task_id:
            # No id: answer for the TENANT. The id used to live only in the requesting
            # tab's state, so a running solve was invisible to every other client —
            # a second planner just saw a board that wasn't changing.
            return Response(current_run(config))
        res = AsyncResult(task_id)
        data = {'task_id': task_id, 'state': res.state, 'ready': res.ready()}
        if res.successful():
            data['result'] = res.result
        elif res.failed():
            data['detail'] = str(res.result)[:500]
        # Whoever notices it finished clears the tenant marker, so a client that stopped
        # polling (tab closed mid-solve) can't leave the board claiming it's still going.
        if res.ready():
            mark_finished(config, task_id=task_id)   # only if still this run's (in the DB)
        return Response(data)

    @extend_schema(request=None, responses={202: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['post'], url_path='dispatch')
    def run_dispatch(self, request):
        """Kick off Layer-2 operator dispatch in the background. Returns a task id; poll
        `solve_status?task_id=` for the coverage summary."""
        if (busy := activity_refusal(self._get_config())):
            return Response({"detail": busy, "code": "run_in_flight"}, status=status.HTTP_409_CONFLICT)
        task = queue_dispatch(self.tenant.id)
        mark_started(self._get_config(), task.id, 'dispatch')
        return Response({'task_id': task.id}, status=status.HTTP_202_ACCEPTED)

    @extend_schema(responses={200: inline_serializer(name="ScheduleCrew", fields={
        "user_ids": serializers.ListField(child=serializers.IntegerField()),
    })})
    @action(detail=False, methods=['get'], url_path='crew')
    def crew(self, request):
        """The dispatchable crew — the people the solver and dispatch schedule (active,
        internal, in a shop-floor group, rostered to a shift). The same set Capacity
        counts as "N crew", so a calendar's headcount can count it too rather than every
        rostered employee."""
        from Tracker.services.scheduling.data import get_dispatchable_operators
        return Response({"user_ids": sorted(o.user_id for o in get_dispatchable_operators(self.tenant))})

    def _hours_range(self, request):
        """(start_date, end_date, start_dt, end_dt) for the hours reports, from ?start /
        ?end. The range is plant days: "today" and each day's midnight bounds are on the
        plant's clock, so a shift clocked at 7 pm in a UTC-5 plant counts today."""
        from datetime import date, timedelta
        from Tracker.services.core.clock import plant_midnight, plant_tz, tenant_today

        def _parse(s, default):
            if not s:
                return default
            try:
                return date.fromisoformat(s)
            except ValueError:
                return default

        tz = plant_tz(self.tenant)
        today = tenant_today(self.tenant)
        start_d = _parse(request.query_params.get('start'), today - timedelta(days=7))
        end_d = _parse(request.query_params.get('end'), today)
        start_dt = plant_midnight(start_d, tz=tz)
        end_dt = plant_midnight(end_d + timedelta(days=1), tz=tz)
        return start_d, end_d, start_dt, end_dt

    @extend_schema(
        parameters=HOURS_RANGE_PARAMS,
        responses={200: inline_serializer(
            name="OperatorHoursReport",
            fields={
                "rows": inline_serializer(
                    name="OperatorHoursRow",
                    fields={
                        "user_id": serializers.IntegerField(),
                        "name": serializers.CharField(),
                        "on_shift_hours": serializers.FloatField(),
                        "direct_hours": serializers.FloatField(),
                        "rework_hours": serializers.FloatField(),
                        "unallocated_hours": serializers.FloatField(),
                    },
                    many=True,
                ),
            },
        )},
    )
    @action(detail=False, methods=['get'], url_path='operator_hours')
    def operator_hours(self, request):
        """Shop hours per operator over a date range — on-shift from the attendance clock;
        direct and rework derived from the step records (services/mes/labor_report.py).
        Scoped to shop-floor operators (Operator / Shift Lead groups)."""
        from Tracker.services.mes.labor_report import operator_hours as _report
        _, _, start_dt, end_dt = self._hours_range(request)
        return Response({'rows': _report(self.tenant, start_dt, end_dt)})

    @extend_schema(
        parameters=HOURS_RANGE_PARAMS,
        responses={200: inline_serializer(
            name="WorkOrderHoursReport",
            fields={
                "rows": inline_serializer(
                    name="WorkOrderHoursRow",
                    fields={
                        "user_id": serializers.IntegerField(),
                        "name": serializers.CharField(),
                        "work_order_id": serializers.CharField(allow_null=True),
                        "work_order": serializers.CharField(),
                        "direct_hours": serializers.FloatField(),
                        "rework_hours": serializers.FloatField(),
                    },
                    many=True,
                ),
            },
        )},
    )
    @action(detail=False, methods=['get'], url_path='work_order_hours')
    def work_order_hours(self, request):
        """Operator × work order × direct/rework hours over a date range — the labour
        hand-off for costing in the system that prices it. Same allocation as Operator
        Hours, so the per-operator totals agree."""
        from Tracker.services.mes.labor_report import work_order_hours as _report
        _, _, start_dt, end_dt = self._hours_range(request)
        return Response({'rows': _report(self.tenant, start_dt, end_dt)})

    @extend_schema(
        parameters=HOURS_RANGE_PARAMS,
        responses={(200, 'text/csv'): OpenApiTypes.BINARY,
                   (200, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'): OpenApiTypes.BINARY},
    )
    @action(detail=False, methods=['get'], url_path=r'work_order_hours/export/(?P<export_format>csv|xlsx)')
    def work_order_hours_export(self, request, export_format: str):
        """The work-order hours as CSV or Excel. Behind export_data like every report,
        and recorded as an export."""
        import io
        import pandas as pd
        from django.http import HttpResponse
        from Tracker.models import StepExecution
        from Tracker.services.core.access_log import record_access
        from Tracker.services.mes.labor_report import work_order_hours as _report
        from Tracker.services.spreadsheet_safety import csv_safe
        from Tracker.throttling import get_client_ip

        start_d, end_d, start_dt, end_dt = self._hours_range(request)
        rows = _report(self.tenant, start_dt, end_dt)
        columns = ['Work order', 'Operator', 'Direct hours', 'Rework hours']
        df = pd.DataFrame([{
            'Work order': r['work_order'], 'Operator': r['name'],
            'Direct hours': r['direct_hours'], 'Rework hours': r['rework_hours'],
        } for r in rows], columns=columns)
        filename = f"work_order_hours_{start_d}_{end_d}.{export_format}"
        if export_format == 'csv':
            content = df.map(csv_safe).to_csv(index=False).encode('utf-8-sig')
            content_type = 'text/csv'
        else:
            from Tracker.services.spreadsheet_safety import xlsx_bytes
            content = xlsx_bytes(df, 'Work order hours')
            content_type = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        response = HttpResponse(content, content_type=content_type)
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        record_access(
            obj=StepExecution, user=request.user, action_type='bulk_export',
            object_repr=f'Export {export_format}: Work order hours ({len(rows)} rows)',
            remote_addr=get_client_ip(request),
            payload={'export_format': export_format, 'row_count': len(rows),
                     'filename': filename, 'start': str(start_d), 'end': str(end_d)},
        )
        return response

    @extend_schema(responses={200: inline_serializer(
        name="SourcingRequirements",
        fields={
            "source": inline_serializer(name="SourceRequirement", many=True, fields={
                "material": serializers.CharField(),
                # MATERIAL (raw material / consumable) vs PART_TYPE (a bought part).
                # Only the part carries a receiving-inspection plan and supplier
                # qualification, so purchasing treats the two differently.
                "buy_kind": serializers.CharField(),
                # Enough to raise an expected receipt from the row without re-keying.
                # item_id is a Material id or a PartTypes id, per buy_kind.
                "item_id": serializers.CharField(),
                "part_number": serializers.CharField(),
                "unit_of_measure": serializers.CharField(),
                "preferred_supplier_id": serializers.CharField(allow_null=True),
                "preferred_supplier_name": serializers.CharField(allow_null=True),
                "qty_short": serializers.IntegerField(),
                # What ELSE would be short if expected replacements on unopened
                # repair-and-return units came true. Beside `qty_short`, never in it:
                # purchasing may buy ahead on it, nothing makes them.
                "forecast_short": serializers.FloatField(),
                "safety_stock": serializers.FloatField(),
                "need_by": serializers.DateField(allow_null=True),
                "lead_time_days": serializers.IntegerField(allow_null=True),
                "order_by": serializers.DateField(allow_null=True),
                "incoming_date": serializers.DateField(allow_null=True),
                # What the core bank could yield of this component. A FORECAST —
                # teardown has not happened — so it rides BESIDE `qty_short` and is
                # never netted against it. Over-counting future supply stops a line;
                # under-counting only buys a part you could have harvested.
                "recoverable": serializers.FloatField(),
                "recoverable_cores": serializers.IntegerField(),
                "recoverable_sources": inline_serializer(
                    name="RecoverableSource", many=True, fields={
                        "core_type": serializers.CharField(),
                        "core_type_id": serializers.CharField(),
                        "cores": serializers.IntegerField(),
                        "per_core": serializers.FloatField(),
                        "quantity": serializers.FloatField(),
                    }),
                # Demand from held work orders, still counted (user ruling 2026-12-17):
                # how much, and from which order and hold, so the buyer may defer it.
                "held": serializers.BooleanField(),
                "held_qty": serializers.FloatField(),
                "held_from": inline_serializer(name="HeldDemand", many=True, fields={
                    "work_order": serializers.CharField(),
                    "qty": serializers.FloatField(),
                    "hold_reason": serializers.CharField(allow_null=True),
                    "hold_kind": serializers.CharField(allow_null=True),
                }),
            }),
            "produce": inline_serializer(name="ProduceRequirement", many=True, fields={
                "work_order": serializers.CharField(),
                "component": serializers.CharField(),
                "qty": serializers.IntegerField(),
                "need_by": serializers.DateField(allow_null=True),
                "status": serializers.CharField(),
                # A held child is still supply; its hold shows (ruling 12/17).
                "held": serializers.BooleanField(),
                "hold_reason": serializers.CharField(allow_null=True),
                "hold_kind": serializers.CharField(allow_null=True),
            }),
            # The forecast turned into a schedulable action: tear down N cores of
            # which type, starting by when. It PROPOSES — creating the teardown work
            # order commits physical cores out of the bank on a forecast, and unlike a
            # MAKE child WO there is no cheap undo once the unit is in pieces.
            "recover": inline_serializer(name="RecoverRequirement", many=True, fields={
                "core_type": serializers.CharField(),
                "core_type_id": serializers.CharField(),
                "cores_to_tear_down": serializers.IntegerField(),
                # Exchange cores RECEIVED and on no work order — what may be committed.
                "cores_available": serializers.IntegerField(),
                # Already committed to a teardown; their yield is counted, not re-proposed.
                "cores_in_flight": serializers.IntegerField(),
                # What accepting commits, oldest received first. A default, not a decision.
                "candidate_cores": inline_serializer(name="RecoverCandidateCore", many=True, fields={
                    "id": serializers.CharField(),
                    "core_number": serializers.CharField(),
                }),
                # The remainder, drawn from bulk core lots: units without an identity yet,
                # which must be given one before a teardown can commit them.
                "candidate_lots": inline_serializer(name="RecoverCandidateLot", many=True, fields={
                    "id": serializers.CharField(),
                    "lot_number": serializers.CharField(),
                    "quantity": serializers.IntegerField(),
                }),
                "lead_time_days": serializers.IntegerField(allow_null=True),
                "need_by": serializers.DateField(allow_null=True),
                # Null when the core type has no authored teardown duration.
                "start_by": serializers.DateField(allow_null=True),
                "components": inline_serializer(name="RecoverComponent", many=True, fields={
                    "component": serializers.CharField(),
                    # Replacement slots on exchange rebuilds recovered stock may fill.
                    "needed": serializers.FloatField(),
                    "on_shelf": serializers.FloatField(),
                    "in_flight": serializers.FloatField(),
                    "covered_by_teardown": serializers.FloatField(),
                    "still_short": serializers.FloatField(),
                }),
            }),
            "tooling": inline_serializer(name="ToolingRequirement", many=True, fields={
                "fixture": serializers.CharField(),
                "kind": serializers.CharField(),
                "need_by": serializers.DateField(allow_null=True),
                "lead_time_days": serializers.IntegerField(allow_null=True),
                "order_by": serializers.DateField(allow_null=True),
            }),
            # What customers are owed, by when: open order lines still to ship. Overdue
            # first, then by due date; no due date last. RFI lines are `tentative`.
            "ship": inline_serializer(name="ShipRequirement", many=True, fields={
                "order_line_id": serializers.CharField(),
                "order_id": serializers.CharField(),
                "order": serializers.CharField(),
                "customer": serializers.CharField(allow_null=True),
                "line_number": serializers.IntegerField(),
                "part_type": serializers.CharField(),
                "part_type_erp_id": serializers.CharField(),
                "due_date": serializers.DateField(allow_null=True),
                "month": serializers.CharField(allow_null=True),
                "overdue": serializers.BooleanField(),
                "tentative": serializers.BooleanField(),
                # NEW_BUILD / REPAIR_RETURN / EXCHANGE — the line's fulfilment.
                "fulfilment": serializers.CharField(),
                "quantity": serializers.IntegerField(),
                "shipped": serializers.IntegerField(),
                "to_ship": serializers.IntegerField(),
                # Of what is still to ship: covered by work orders, and not yet planned.
                "planned": serializers.IntegerField(),
                "unplanned": serializers.IntegerField(),
                "ready": serializers.IntegerField(),
                "note": serializers.CharField(),
            }),
        },
    )})
    @action(detail=False, methods=['get'], url_path='requirements')
    def requirements(self, request):
        """Sourcing & production requirements for open demand — what to buy (source),
        what to make (produce), and tooling to acquire, with lead-time-driven order-by
        dates."""
        from Tracker.services.mes.requirements import sourcing_requirements
        return Response(sourcing_requirements(self.tenant))

    @extend_schema(
        parameters=[OpenApiParameter(
            name='horizon_days', type=OpenApiTypes.INT, required=False,
            description="Horizon used to judge 'starts past the horizon' when there is "
                        "no active schedule yet (default 30).")],
        responses={200: inline_serializer(name='UnscheduledDiagnosis', fields={
            'schedule_id': serializers.CharField(allow_null=True),
            'solved_at': serializers.DateTimeField(allow_null=True),
            'is_stale': serializers.BooleanField(),
            'horizon_start': serializers.DateTimeField(),
            'horizon_end': serializers.DateTimeField(),
            'open_work_orders': serializers.IntegerField(),
            'open_units': serializers.IntegerField(),
            'unscheduled_work_orders': serializers.IntegerField(),
            'counts': serializers.DictField(child=serializers.IntegerField()),
            # Certifications / calibrations running out inside the horizon on resources
            # the open work needs — the cause when work there goes late or uncovered.
            'lapsing': inline_serializer(
                name='LapsingInHorizon', many=True, fields={
                    'kind': serializers.ChoiceField(choices=['operator', 'machine', 'gauge']),
                    'name': serializers.CharField(),
                    'what': serializers.CharField(),
                    'lapses_on': serializers.DateField(),
                    'steps': serializers.ListField(child=serializers.CharField()),
                }),
            'work_orders': inline_serializer(
                name='UnscheduledWorkOrder', many=True, fields={
                    'work_order_id': serializers.CharField(),
                    'erp_id': serializers.CharField(),
                    'part_type': serializers.CharField(allow_null=True),
                    'process': serializers.CharField(allow_null=True),
                    'status': serializers.CharField(),
                    'priority': serializers.IntegerField(),
                    'quantity': serializers.IntegerField(),
                    'due_date': serializers.DateField(allow_null=True),
                    'expected_start': serializers.DateField(allow_null=True),
                    'open_units': serializers.IntegerField(),
                    'scheduled_units': serializers.IntegerField(),
                    'reason': serializers.CharField(),
                    'reason_label': serializers.CharField(),
                    'detail': serializers.CharField(),
                    'fix': serializers.CharField(),
                }),
        })},
    )
    @action(detail=False, methods=['get'], url_path='unscheduled')
    def unscheduled(self, request):
        """Why isn't this on the board? — every work order with open units the active
        schedule doesn't fully cover, each with the single most actionable reason
        (held / no routing / no timings / unstaffable / material / outside horizon /
        not solved) and the fix for it."""
        from Tracker.services.scheduling.diagnostics import diagnose_unscheduled
        # The tenant's own solve horizon unless asked: judged over 30 days, the panel
        # explained gaps over a window the solver doesn't use.
        days = (_int_param(request, 'horizon_days', 30, 1, 365)
                if request.query_params.get('horizon_days') else None)
        return Response(diagnose_unscheduled(self.tenant, horizon_days=days))

    # --- Rough-cut capacity planning (the coarse layer above CP-SAT) ---------

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name='months', type=OpenApiTypes.INT, required=False,
                description="Monthly buckets to project (1-60, default 12)."),
            OpenApiParameter(
                name='critical_only', type=OpenApiTypes.BOOL, required=False,
                description="Return only work centres flagged `is_critical`. "
                            "Presentation filter — load and capacity are computed over "
                            "every centre either way, so a row's numbers do not change."),
        ],
        responses={200: inline_serializer(name='CapacityLoad', fields={
            'buckets': serializers.ListField(child=serializers.CharField()),
            'labor': inline_serializer(name='LaborCapacity', fields={
                'name': serializers.CharField(),
                'crew_size': serializers.IntegerField(),
                'series': inline_serializer(name='LaborBucket', many=True, fields={
                    'bucket': serializers.CharField(),
                    'capacity_hours': serializers.FloatField(),
                    'load_hours': serializers.FloatField(),
                    # Of the load: hours from firm order lines not yet in work orders,
                    # from RFI (tentative) lines, and from unclaimed volume forecast.
                    'order_line_hours': serializers.FloatField(),
                    'tentative_hours': serializers.FloatField(),
                    'forecast_hours': serializers.FloatField(),
                    'utilization': serializers.FloatField(allow_null=True)})}),
            # Certification-limited labour. The aggregate `labor` lane answers "have
            # we enough people"; these answer "have we enough of the RIGHT people" —
            # the question a single crew count hides, and the one the solver refuses a
            # plan over after rough-cut said it was fine.
            'labor_pools': inline_serializer(
                name='LaborPoolCapacity', many=True, fields={
                    'name': serializers.CharField(),
                    'qualified': serializers.IntegerField(),
                    'series': inline_serializer(name='LaborPoolBucket', many=True, fields={
                        'bucket': serializers.CharField(),
                        'capacity_hours': serializers.FloatField(),
                        'load_hours': serializers.FloatField(),
                        'order_line_hours': serializers.FloatField(),
                        'tentative_hours': serializers.FloatField(),
                        'forecast_hours': serializers.FloatField(),
                        'utilization': serializers.FloatField(allow_null=True)})}),
            'work_centers': inline_serializer(
                name='WorkCenterCapacity', many=True, fields={
                    'id': serializers.CharField(),
                    'name': serializers.CharField(),
                    'is_critical': serializers.BooleanField(),
                    'series': inline_serializer(name='WorkCenterBucket', many=True, fields={
                        'bucket': serializers.CharField(),
                        'capacity_hours': serializers.FloatField(),
                        'load_hours': serializers.FloatField(),
                        'order_line_hours': serializers.FloatField(),
                        'tentative_hours': serializers.FloatField(),
                        'forecast_hours': serializers.FloatField(),
                        'utilization': serializers.FloatField(allow_null=True)})}),
            # Back-scheduled release dates — the actionable half of this endpoint. The
            # heatmap says WHERE it is tight; this says what has to start, and what is
            # already late to. `is_estimate` marks a derived date rather than one a
            # planner set: RCCP suggests, it never writes `expected_start`.
            'planned_releases': inline_serializer(
                name='PlannedRelease', many=True, fields={
                    'work_order_id': serializers.CharField(),
                    'erp_id': serializers.CharField(),
                    'planned_start': serializers.DateField(),
                    'due_date': serializers.DateField(allow_null=True),
                    'overdue': serializers.BooleanField(),
                    # No dates at all: release as soon as possible — not late.
                    'asap': serializers.BooleanField(),
                    'is_estimate': serializers.BooleanField(),
                    'released': serializers.BooleanField()}),
            # Orders containing an operation with no timing at all. Such a step costs
            # zero hours and zero lead days, so it reads as free rather than unknown —
            # everything above is a floor for these, not an estimate.
            'untimed_orders': inline_serializer(
                name='UntimedOrder', many=True, fields={
                    'erp_id': serializers.CharField(),
                    'step_count': serializers.IntegerField()}),
            # What the work-centre lane is showing, and out of how many. Without the
            # total a filtered view is indistinguishable from a shop with two centres.
            'work_center_total': serializers.IntegerField(),
            'critical_only': serializers.BooleanField(),
            # Open order lines not yet planned into work orders. Their hours ARE in the
            # lanes above, placed by due date on the approved routing; `unplaceable`
            # lists the lines that couldn't be placed and so aren't.
            'unplanned_demand': inline_serializer(name='UnplannedDemand', fields={
                'lines': serializers.IntegerField(),
                'units': serializers.IntegerField(),
                'labor_hours': serializers.FloatField(),
                'placed_lines': serializers.IntegerField(),
                # Of the placed lines, those on RFI orders: tentative, shaded apart.
                'tentative_lines': serializers.IntegerField(),
                'unplaceable': inline_serializer(name='UnplaceableOrderLine', many=True, fields={
                    'order': serializers.CharField(),
                    'order_id': serializers.CharField(),
                    'line_number': serializers.IntegerField(),
                    'part_type': serializers.CharField(),
                    'quantity': serializers.IntegerField(),
                    'reason': serializers.CharField()})}),
            # The volume forecast's unclaimed remainder (forecast less firm and RFI
            # orders due that month), placed as due at each month's end. Its hours are
            # in the lanes as forecast_hours.
            'forecast_demand': inline_serializer(name='ForecastDemand', fields={
                # Units placed in the load (net of the demand time fence) — the same
                # units `labor_hours` costs. Unplaceable ones are counted apart.
                'units': serializers.IntegerField(),
                'unplaceable_units': serializers.IntegerField(),
                'labor_hours': serializers.FloatField(),
                'unplaceable': inline_serializer(name='UnplaceableForecast', many=True, fields={
                    'part_type': serializers.CharField(),
                    'month': serializers.CharField(),
                    'quantity': serializers.IntegerField(),
                    'reason': serializers.CharField()})}),
            # Material demand on the same buckets. A separate shape from the capacity
            # lanes on purpose: a material has no hourly capacity, it has a balance, so
            # the comparison is cumulative demand against on-hand plus what arrives by
            # then. Calling those fields "hours" would be a lie the UI then repeats.
            'materials': inline_serializer(
                name='MaterialLoad', many=True, fields={
                    'id': serializers.CharField(),
                    # MATERIAL (raw material) or PART_TYPE (a bought part).
                    'kind': serializers.CharField(),
                    'name': serializers.CharField(),
                    # The ERP's key: a material's part number, a part type's ERP id.
                    'part_number': serializers.CharField(),
                    # Every quantity here is in stock units; how it is bought sits beside.
                    'unit_of_measure': serializers.CharField(),
                    'purchase_unit': serializers.CharField(),
                    'units_per_purchase_unit': serializers.FloatField(allow_null=True),
                    'on_hand': serializers.FloatField(),
                    # Inbound lots promised within the horizon, plus late ones (promised
                    # before it and still expected), which count in the current month.
                    'incoming': serializers.FloatField(),
                    'incoming_late': serializers.FloatField(),
                    # When to act: the first month the balance goes short, and that
                    # month's first day less the purchase lead time. Null when never
                    # short in the horizon. Only the first shortage — not a buying plan.
                    'lead_time_days': serializers.IntegerField(allow_null=True),
                    'first_short_month': serializers.CharField(allow_null=True),
                    'order_by': serializers.DateField(allow_null=True),
                    'order_by_late': serializers.BooleanField(),
                    # Short earlier than firm demand alone makes it — only once RFI or
                    # forecast is added: from which month, and on what ('RFI',
                    # 'forecast', 'RFI and forecast'). No order-by for that.
                    'watch_from': serializers.CharField(allow_null=True),
                    'watch_on': serializers.CharField(allow_null=True),
                    'safety_stock': serializers.FloatField(),
                    # Demand from held work orders: still owed, marked as Requirements
                    # marks it — how much, and from which order and why.
                    'held': serializers.BooleanField(),
                    'held_qty': serializers.FloatField(),
                    'held_from': serializers.ListField(child=serializers.DictField()),
                    'series': inline_serializer(
                        name='MaterialBucket', many=True, fields={
                            'bucket': serializers.CharField(),
                            'demand': serializers.FloatField(),
                            # firm / tentative / forecast → quantity in this bucket.
                            'demand_by_band': serializers.DictField(child=serializers.FloatField()),
                            'cumulative_demand': serializers.FloatField(),
                            'available': serializers.FloatField(),
                            'remaining_cover': serializers.FloatField(),
                            'short': serializers.BooleanField()})}),
        })},
    )
    @action(detail=False, methods=['get'], url_path='capacity-load')
    def capacity_load(self, request):
        """Rough-cut capacity vs load per resource, in monthly buckets. Aggregate
        arithmetic, not a solve — this answers "where are we tight next quarter?" over a
        horizon far past what CP-SAT plans in detail."""
        from Tracker.services.planning.rccp import build_capacity_load
        return Response(build_capacity_load(
            self.tenant,
            months=_int_param(request, 'months', default=12, lo=1, hi=60),
            critical_only=str(request.query_params.get('critical_only', '')).lower()
            in ('1', 'true', 'yes'),
        ))

    @extend_schema(
        parameters=[OpenApiParameter('months', OpenApiTypes.INT, required=False,
                                     description="Months from the current one (default 24).")],
        responses={(200, 'text/csv'): OpenApiTypes.BINARY,
                   (200, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'): OpenApiTypes.BINARY},
    )
    @action(detail=False, methods=['get'], url_path=r'material-outlook/export/(?P<export_format>csv|xlsx)')
    def material_outlook_export(self, request, export_format: str):
        """The material spread: one row per bought item, keyed as the ERP keys it, with
        its demand per month in stock units — firm work, RFI deals and unclaimed forecast
        together — beside its purchase unit and conversion, on-hand, incoming and the
        balance left at the end. Beside it, WHEN to act: the first month FIRM demand
        runs it short and the order-by date for it (that month's first day less the lead
        time); a shortage only RFI or forecast demand causes is a "Watch from" instead.
        A spread, not a plan: no order quantities, lot sizing or later shortages rolled
        forward; buying is the ERP's. Behind export_data like every report."""
        import io
        import pandas as pd
        from django.http import HttpResponse
        from Tracker.models import Material
        from Tracker.services.core.access_log import record_access
        from Tracker.services.planning.rccp import build_capacity_load
        from Tracker.services.spreadsheet_safety import csv_safe
        from Tracker.throttling import get_client_ip

        months = _int_param(request, 'months', default=24, lo=1, hi=60)
        load = build_capacity_load(self.tenant, months=months)
        buckets = load['buckets']
        unit_label = {'STOCK': 'Stock unit', 'BOX': 'Box', 'LB': 'Pound'}
        columns = ['Item', 'Name', 'Kind', 'Stock unit', 'Purchase unit',
                   'Stock units per purchase unit', 'On hand', 'Safety stock',
                   'Incoming', 'Incoming (late)', 'Lead time (days)', 'First short (firm)', 'Order by', 'Late',
                   'Watch from', *buckets, 'Total demand', 'Balance at end']
        rows = []
        for m in load['materials']:
            demand = [b['demand'] for b in m['series']]
            rows.append({
                'Item': m['part_number'], 'Name': m['name'],
                'Kind': 'Material' if m['kind'] == 'MATERIAL' else 'Bought part',
                'Stock unit': m['unit_of_measure'],
                'Purchase unit': unit_label.get(m['purchase_unit'], m['purchase_unit']),
                # Blank where the item is bought in its stock unit — nothing to convert.
                'Stock units per purchase unit': (
                    m['units_per_purchase_unit'] if m['purchase_unit'] != 'STOCK' else None),
                'On hand': m['on_hand'], 'Safety stock': m['safety_stock'],
                'Incoming': m['incoming'],
                # Already past its promised date and still expected: counted as supply
                # in the current month.
                'Incoming (late)': m['incoming_late'] or None,
                # When to act on the FIRST shortage only — not a buying plan.
                'Lead time (days)': m['lead_time_days'],
                # FIRM demand's first shortage — the lane's red cells count all demand.
                'First short (firm)': m['first_short_month'],
                'Order by': m['order_by'].isoformat() if m['order_by'] else None,
                'Late': 'Late' if m['order_by_late'] else None,
                # Short earlier only once RFI or forecast demand is added: watch, not order.
                'Watch from': (f"{m['watch_from']} (on {m['watch_on']})"
                               if m['watch_from'] else None),
                **dict(zip(buckets, demand)),
                'Total demand': round(sum(demand), 2),
                # Free stock left after everything through the last month: on hand less
                # safety stock, plus incoming, less demand. Negative = short.
                'Balance at end': m['series'][-1]['remaining_cover'] if m['series'] else None,
            })
        df = pd.DataFrame(rows, columns=columns)
        from Tracker.services.core.clock import tenant_today
        filename = f"material_outlook_{tenant_today(self.tenant)}_{months}m.{export_format}"
        if export_format == 'csv':
            content = df.map(csv_safe).to_csv(index=False).encode('utf-8-sig')
            content_type = 'text/csv'
        else:
            from Tracker.services.spreadsheet_safety import xlsx_bytes
            content = xlsx_bytes(df, 'Material outlook')
            content_type = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        response = HttpResponse(content, content_type=content_type)
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        record_access(
            obj=Material, user=request.user, action_type='bulk_export',
            object_repr=f'Export {export_format}: Material outlook ({len(rows)} rows)',
            remote_addr=get_client_ip(request),
            payload={'export_format': export_format, 'row_count': len(rows),
                     'filename': filename, 'months': months},
        )
        return response

    @extend_schema(
        parameters=[
            OpenApiParameter(name='part_type', type=OpenApiTypes.UUID, required=True,
                             description="Part type to quote."),
            OpenApiParameter(name='quantity', type=OpenApiTypes.INT, required=True),
            OpenApiParameter(name='target_date', type=OpenApiTypes.DATE, required=True,
                             description="Requested due date (YYYY-MM-DD)."),
            OpenApiParameter(name='months', type=OpenApiTypes.INT, required=False),
        ],
        # Typed, unlike the `OpenApiTypes.OBJECT` blob this used to declare. An untyped
        # response means the generated client has nothing to check, so the contract lived
        # in a Python dict literal and a hand-written TS type with nothing tying them —
        # rename a key here and the page silently renders undefined.
        responses={200: inline_serializer(name='CapableToPromise', fields={
            'feasible': serializers.BooleanField(),
            # Present only on the refusals that never got as far as an arithmetic answer
            # (no routing, no process, target outside the horizon).
            'reason': serializers.CharField(required=False),
            'target_bucket': serializers.CharField(required=False, allow_null=True),
            # The date the promise was asked about. `target_bucket` is its month, and
            # a refusal measured to the date must not be reported as its month — see
            # the note in `rccp.capable_to_promise`.
            'target_date': serializers.CharField(required=False, allow_null=True),
            'binding_resources': inline_serializer(
                name='CtpBindingResource', many=True, required=False, fields={
                    'resource': serializers.CharField(),
                    'need': serializers.FloatField(),
                    'free_through_target': serializers.FloatField(),
                    # What fills the resource through the target, in hours by band:
                    # work_orders / firm (order lines) / tentative (RFI) / forecast.
                    'load_by_band': serializers.DictField(child=serializers.FloatField())}),
            'earliest_feasible_bucket': serializers.CharField(
                required=False, allow_null=True),
            # Elapsed lead time the route needs (work at this quantity, vendor trips,
            # measured queue and move), the earliest date it allows, and whether the
            # due date is earlier — a refusal on lead time rather than hours.
            'lead_time_days': serializers.FloatField(required=False),
            'earliest_by_lead_time': serializers.CharField(required=False),
            'lead_time_short': serializers.BooleanField(required=False),
            # Material: bought items short by the due month and their purchase lead
            # times; when they'd be in; short items with no lead time set (named, not
            # blocking); the earliest promise (later of route and material); and the
            # binding reason when the due date is sooner.
            'material_short': serializers.BooleanField(required=False),
            'material_ready_date': serializers.CharField(required=False, allow_null=True),
            'material_short_items': serializers.ListField(child=serializers.DictField(), required=False),
            'material_no_lead_time': serializers.ListField(child=serializers.DictField(), required=False),
            'earliest_promise_date': serializers.CharField(required=False),
            'lead_reason': serializers.CharField(required=False, allow_null=True),
            # True when the earliest fit is the due date's own month — it fits by
            # month end but not by the date asked for, so the caller should say
            # "end of <bucket>" rather than a bare label that reads as the refusal.
            'earliest_is_target_bucket': serializers.BooleanField(required=False),
            'quantity': serializers.IntegerField(required=False),
            # Of the quantity: how much the unclaimed forecast already expected (it
            # carries that load), from which months, and how much needed free capacity.
            'forecast_absorbed': serializers.IntegerField(required=False),
            'forecast_absorbed_from': inline_serializer(
                name='CtpForecastAbsorbed', many=True, required=False, fields={
                    'month': serializers.CharField(),
                    'quantity': serializers.IntegerField(),
                    # From the due month's own forecast: its hours may fall after the
                    # due date, so these units are re-booked to fit by the due date.
                    'rebooked': serializers.BooleanField()}),
            'needs_capacity_quantity': serializers.IntegerField(required=False),
            'forecast_rebooked_before_due': serializers.IntegerField(required=False),
            # Keyed by resource name ("labor", then each work centre), so the shape is a
            # map rather than a fixed set of fields.
            'work_content_hours': serializers.DictField(
                child=serializers.FloatField(), required=False),
        }), 400: OpenApiTypes.OBJECT},
    )
    @action(detail=False, methods=['get'], url_path='capable-to-promise')
    def capable_to_promise(self, request):
        """Could we take this order? Explodes the part type's routing, adds it to
        everything planned (work orders, open order lines, unclaimed forecast — the
        part of the order the forecast already expected consumes it), and reports whether free capacity absorbs it by the target date
        — plus the binding resource and the earliest date that would work.

        Capacity is CUMULATIVE: an order due in March may use every free hour between
        now and March, so this doesn't reject anything larger than a single month."""
        from datetime import date as _date
        from Tracker.services.planning.rccp import capable_to_promise as ctp

        part_type = request.query_params.get('part_type')
        if not part_type:
            return Response({'detail': '`part_type` is required.'},
                            status=status.HTTP_400_BAD_REQUEST)
        import uuid
        try:
            uuid.UUID(str(part_type))
        except ValueError:
            return Response({'detail': '`part_type` must be a part type id.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            quantity = int(request.query_params.get('quantity', 0))
        except (TypeError, ValueError):
            quantity = 0
        if quantity <= 0:
            return Response({'detail': '`quantity` must be a positive integer.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            target = _date.fromisoformat(request.query_params.get('target_date', ''))
        except ValueError:
            return Response({'detail': '`target_date` must be YYYY-MM-DD.'},
                            status=status.HTTP_400_BAD_REQUEST)

        return Response(ctp(self.tenant, part_type, quantity, target,
                            months=_int_param(request, 'months', default=12, lo=1, hi=60)))


class ScheduledTaskViewSet(TenantScopedMixin, viewsets.ReadOnlyModelViewSet):
    """Read the scheduled tasks (Gantt rows); pin/unpin a task."""
    queryset = ScheduledTask.unscoped.select_related(
        'part__work_order', 'part__core_role', 'step__work_center',
        'step__outside_supplier', 'machine', 'assigned_operator')
    serializer_class = ScheduledTaskSerializer
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ['schedule', 'machine', 'assigned_operator', 'is_pinned', 'fence_zone']
    ordering_fields = ['start_time', 'end_time']
    ordering = ['start_time']
    action_permissions = {
        'pin': ['change_scheduledtask'], 'move': ['change_scheduledtask'],
        'move_batch': ['change_scheduledtask'], 'pin_batch': ['change_scheduledtask'],
        # A schedule edit like its siblings — not a part edit (batch 61, 13).
        'batch_membership': ['change_scheduledtask'],
        'reassign_machine': ['change_scheduledtask'],
        'reassign_operator': ['change_scheduledtask'],
        'bulk_reassign_machine': ['change_scheduledtask'],
        'bulk_reassign_operator': ['change_scheduledtask'],
        # Machine and operator names: staff who read schedules, not portal customers.
        'reassign_options': ['view_scheduleresult'],
    }
    crud_exempt_actions = {
        'pin', 'move', 'move_batch', 'pin_batch', 'batch_membership',
        'reassign_machine', 'reassign_operator', 'reassign_options',
        'bulk_reassign_machine', 'bulk_reassign_operator',
    }

    @extend_schema(request=PinRequestSerializer, responses={200: ScheduledTaskSerializer})
    @action(detail=True, methods=['post'])
    def pin(self, request, pk=None):
        """Pin or unpin a task (planner override); marks the schedule stale so the
        next solve is known to be needed."""
        task = self.get_object()
        body = PinRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        if (refused := self._edit_refusal([task])) is not None:
            return refused
        # One path with pin_batch: recorded for Undo, schedule marked stale.
        pin_batch([task], body.validated_data['is_pinned'], user=request.user)
        task.refresh_from_db()
        return Response(ScheduledTaskSerializer(task).data)

    @staticmethod
    def _edit_refusal(tasks):
        """A 409 when an edit on these tasks can't be made now (edits.edit_refusal), or
        None."""
        from Tracker.services.scheduling.edits import edit_refusal
        for schedule in {t.schedule for t in tasks}:
            reason = edit_refusal(schedule)
            if reason:
                return Response({'detail': reason, 'code': 'edit_refused'}, status=status.HTTP_409_CONFLICT)
        return None

    @extend_schema(
        request=MoveRequestSerializer,
        # The task, plus what moved with it. Declared rather than left as the bare
        # serializer: the response really does carry extra fields now, and the generated
        # zod client rejects a response the schema doesn't describe — a browser-only
        # failure invisible to tsc and to the backend tests.
        # Just the outcome. It used to echo the whole task, but nothing reads that —
        # the client refetches the schedule on settle — and spreading a serializer plus
        # extra keys makes a contract nobody can state accurately.
        responses={200: inline_serializer(name='MoveResult', fields={
            'id': serializers.CharField(),
            'rippled_count': serializers.IntegerField(),
            'rippled_task_ids': serializers.ListField(child=serializers.CharField()),
        }), 422: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=['post'])
    def move(self, request, pk=None):
        """Drag-to-reschedule (Layer 1). Validates the drop against the cheap local
        constraints (horizon, release, predecessor precedence); on success pins the task
        at the new time, PUSHES any unpinned downstream operations that would now
        overlap it, and marks the schedule stale so the next Solve reflows the rest.

        Rippling is what makes a forward move possible at all: the successor check used
        to refuse any move that finished after a successor started, which is every
        forward move on a job with downstream work scheduled. A pinned successor still
        refuses, naming itself, because a pin is a planner's decision.

        Returns 422 with a reason when the drop violates a local constraint."""
        task = self.get_object()
        body = MoveRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        if (refused := self._edit_refusal([task])) is not None:
            return refused
        try:
            task, rippled = move_task(
                task, body.validated_data['start_time'], user=request.user)
        except MoveRejected as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        return Response({
            'id': str(task.id),
            # How much moved with it, so the UI can say so rather than leaving the
            # planner to notice a dozen bars shifted.
            'rippled_count': len(rippled),
            'rippled_task_ids': [str(t.id) for t in rippled],
        })

    @extend_schema(
        request=MoveBatchRequestSerializer,
        responses={200: OpenApiTypes.OBJECT, 422: OpenApiTypes.OBJECT},
    )
    @action(detail=False, methods=['post'])
    def move_batch(self, request):
        """Re-anchor a work-order batch (a WO's parts at one operation) to a new start;
        every part shifts by the same delta, keeping the batch's spacing. Validated per
        part; 422 (whole move refused) if any part breaks a local constraint."""
        body = MoveBatchRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        tasks = list(self.get_queryset().filter(pk__in=body.validated_data['task_ids']))
        if not tasks:
            return Response({'detail': 'No matching tasks.'}, status=status.HTTP_404_NOT_FOUND)
        if (refused := self._edit_refusal(tasks)) is not None:
            return refused
        try:
            moved = move_batch(tasks, body.validated_data['start_time'], user=request.user)
        except MoveRejected as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        return Response({'moved': moved})

    @extend_schema(request=PinBatchRequestSerializer, responses={200: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['post'])
    def pin_batch(self, request):
        """Pin/unpin every part of a work-order batch; marks the schedule stale."""
        body = PinBatchRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        tasks = list(self.get_queryset().filter(pk__in=body.validated_data['task_ids']))
        if not tasks:
            return Response({'detail': 'No matching tasks.'}, status=status.HTTP_404_NOT_FOUND)
        if (refused := self._edit_refusal(tasks)) is not None:
            return refused
        pinned = pin_batch(tasks, body.validated_data["is_pinned"], user=request.user)
        return Response({'pinned': pinned})

    @extend_schema(request=BatchMembershipRequestSerializer, responses={200: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['post'], url_path='batch-membership')
    def batch_membership(self, request):
        """Direct-manipulation batch control. `merge=true` → rejoin the WO+step cohort:
        unpin the parts (the solver batches the unpinned cohort) and snap them onto the
        cohort's slot so the ×N cell collapses now. `merge=false` → break apart: lay the
        parts in separate slots and PIN them (separate fixed bars). Applies immediately and
        marks the schedule stale; the next Solve forms/optimizes the batch."""
        from Tracker.services.scheduling.manual_move import regroup_batch
        body = BatchMembershipRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        tasks = list(self.get_queryset().filter(
            pk__in=body.validated_data['task_ids'], part__isnull=False,
        ))
        if not tasks:
            return Response(
                {'detail': 'No matching part tasks (cores have no lot).'},
                status=status.HTTP_404_NOT_FOUND,
            )
        if (refused := self._edit_refusal(tasks)) is not None:
            return refused
        from Tracker.services.scheduling.manual_move import MoveRejected
        try:
            changed = regroup_batch(tasks, merge=body.validated_data["merge"], user=request.user)
        except MoveRejected as exc:   # running or finished work in the selection
            return Response({"detail": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        return Response({'changed': changed, 'merged': body.validated_data['merge']})

    # OpenApiTypes.OBJECT generates a bare {} -- enough to pass --fail-on-warn,
    # but it tells the client nothing, so both reassign dialogs had to read
    # `(data as any)?.machines`. Both lists are {id, name} pairs and are always
    # present (possibly empty).
    @extend_schema(
        request=None,
        responses={200: inline_serializer(
            name='ReassignOptions',
            fields={
                'machines': serializers.ListField(child=inline_serializer(
                    name='ReassignMachineOption',
                    fields={'id': serializers.CharField(), 'name': serializers.CharField()},
                )),
                'operators': serializers.ListField(child=inline_serializer(
                    name='ReassignOperatorOption',
                    fields={'id': serializers.CharField(), 'name': serializers.CharField()},
                )),
            },
        )},
    )
    @action(detail=True, methods=['get'], url_path='reassign-options')
    def reassign_options(self, request, pk=None):
        """Machines eligible for this task's step + operators qualified for it — the
        options the detail dialog's reassign dropdowns show."""
        from Tracker.services.mes.parts import production_machines
        from Tracker.services.training import get_qualified_users_for_step
        task = self.get_object()
        # The step's production machines (tooling it names isn't a machine to run on),
        # in service records only — an archived machine isn't offered.
        machines = [{'id': str(m.id), 'name': m.name}
                    for m in production_machines(task.step_id) if not m.archived]
        # The crew dispatch schedules from (active shop-floor operators with a shift),
        # narrowed to who is qualified. "Qualified" alone is every user in the tenant
        # when a step has no training requirement — customers and office staff included.
        from Tracker.services.scheduling.data import get_dispatchable_operators
        crew = {o.user_id for o in get_dispatchable_operators(self.tenant)}
        # Qualified on the machine the start would run on too (its type may need its
        # own training): the task's, else the step's authored one — the gate's machine.
        from Tracker.services.mes.parts import authored_machine
        wo = task.part.work_order if task.part_id else None
        machine = task.machine or authored_machine(task.step_id)
        operators = [
            {'id': str(u.id), 'name': (u.get_full_name() or u.username)}
            for u in get_qualified_users_for_step(
                task.step, process=getattr(wo, 'process', None),
                equipment_type=getattr(machine, 'equipment_type', None), tenant=self.tenant)
            if u.id in crew
        ]
        return Response({'machines': machines, 'operators': operators})

    @extend_schema(request=ReassignMachineRequestSerializer, responses={200: OpenApiTypes.OBJECT})
    @action(detail=True, methods=['post'], url_path='reassign-machine')
    def reassign_machine(self, request, pk=None):
        """Put this task on a specific machine (planner override) + pin it. Applies now;
        the next Solve keeps it there (machine-pin). Warns if the machine isn't eligible."""
        from Tracker.models import Equipments
        from Tracker.services.scheduling.manual_move import reassign_machine as svc
        task = self.get_object()
        body = ReassignMachineRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        # tenant-safe: .objects auto-scopes to the current tenant (request context).
        machine = Equipments.objects.filter(pk=body.validated_data['machine_id']).first()
        if machine is None:
            return Response({'detail': 'Unknown machine.'}, status=status.HTTP_400_BAD_REQUEST)
        if (refused := self._edit_refusal([task])) is not None:
            return refused
        try:
            result = svc(task, machine, user=request.user)
        except MoveRejected as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        return Response({**result, **ScheduledTaskSerializer(task).data})

    @extend_schema(request=ReassignOperatorRequestSerializer, responses={200: OpenApiTypes.OBJECT})
    @action(detail=True, methods=['post'], url_path='reassign-operator')
    def reassign_operator(self, request, pk=None):
        """Assign / re-assign / clear (null) the operator on this task (manual coverage).
        Applies now; warns if the operator isn't qualified for the step."""
        from django.contrib.auth import get_user_model
        from Tracker.services.scheduling.manual_move import reassign_operator as svc
        User = get_user_model()
        task = self.get_object()
        body = ReassignOperatorRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        op_id = body.validated_data['operator_id']
        operator = None
        if op_id is not None:
            operator = User.objects.filter(active_member_q(self.tenant), pk=op_id).first()  # a member here, wherever homed
            if operator is None:
                return Response({'detail': 'Unknown operator.'}, status=status.HTTP_400_BAD_REQUEST)
            why = _not_on_crew(operator, self.tenant)
            if why:
                return Response({'detail': why}, status=status.HTTP_400_BAD_REQUEST)
        if (refused := self._edit_refusal([task])) is not None:
            return refused
        from Tracker.services.scheduling.manual_move import MoveRejected
        try:
            result = svc(task, operator, user=request.user)
        except MoveRejected as exc:   # running or finished work keeps who ran it
            return Response({"detail": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        return Response({**result, **ScheduledTaskSerializer(task).data})

    @extend_schema(request=BulkReassignMachineRequestSerializer, responses={200: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['post'], url_path='bulk-reassign-machine')
    def bulk_reassign_machine(self, request):
        """Move several selected tasks onto one machine (planner override) + pin them.
        Applies now; returns {changed, warnings} (a warning per distinct step the machine
        isn't authored for). The next Solve keeps them there (machine-pin)."""
        from Tracker.models import Equipments
        from Tracker.services.scheduling.manual_move import bulk_reassign_machine as svc
        body = BulkReassignMachineRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        # tenant-safe: .objects auto-scopes to the current tenant (request context).
        machine = Equipments.objects.filter(pk=body.validated_data['machine_id']).first()
        if machine is None:
            return Response({'detail': 'Unknown machine.'}, status=status.HTTP_400_BAD_REQUEST)
        tasks = list(self.get_queryset().filter(
            pk__in=body.validated_data['task_ids']).select_related('step', 'schedule'))
        if not tasks:
            return Response({'detail': 'No matching tasks.'}, status=status.HTTP_404_NOT_FOUND)
        if (refused := self._edit_refusal(tasks)) is not None:
            return refused
        try:
            return Response(svc(tasks, machine, user=request.user))
        except MoveRejected as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    @extend_schema(request=BulkReassignOperatorRequestSerializer, responses={200: OpenApiTypes.OBJECT})
    @action(detail=False, methods=['post'], url_path='bulk-reassign-operator')
    def bulk_reassign_operator(self, request):
        """Assign / clear (null) one operator across several selected tasks — bulk manual
        coverage. Applies now; returns {changed, warnings} (warns, listing steps the
        operator isn't trained for)."""
        from django.contrib.auth import get_user_model
        from Tracker.services.scheduling.manual_move import bulk_reassign_operator as svc
        User = get_user_model()
        body = BulkReassignOperatorRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        op_id = body.validated_data['operator_id']
        operator = None
        if op_id is not None:
            operator = User.objects.filter(active_member_q(self.tenant), pk=op_id).first()  # a member here, wherever homed
            if operator is None:
                return Response({'detail': 'Unknown operator.'}, status=status.HTTP_400_BAD_REQUEST)
            why = _not_on_crew(operator, self.tenant)
            if why:
                return Response({'detail': why}, status=status.HTTP_400_BAD_REQUEST)
        tasks = list(self.get_queryset().filter(
            pk__in=body.validated_data['task_ids']).select_related('step', 'schedule'))
        if not tasks:
            return Response({'detail': 'No matching tasks.'}, status=status.HTTP_404_NOT_FOUND)
        if (refused := self._edit_refusal(tasks)) is not None:
            return refused
        from Tracker.services.scheduling.manual_move import MoveRejected
        try:
            return Response(svc(tasks, operator, user=request.user))
        except MoveRejected as exc:   # running or finished work keeps who ran it
            return Response({"detail": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)


class FixtureViewSet(TenantScopedMixin, ListMetadataMixin, CSVImportMixin, DataExportMixin,
                     viewsets.ModelViewSet):
    """CRUD for shared, quantity-limited scheduling resources — fixtures, cutting tools,
    dies, and NC programs. Assigning a resource to steps makes the solver serialize those
    operations against the quantity available (cumulative capacity)."""
    queryset = Fixture.unscoped.all().prefetch_related('required_by_steps')
    serializer_class = FixtureSerializer
    # The steps that need it are authored on the step (Steps.required_tooling, under
    # change control — 10b); the import no longer carries them.
    csv_import_serializer = create_import_serializer_for_model(
        Fixture, lookup_fields=['id', 'name'])
    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    filterset_fields = ['kind']
    search_fields = ['name']
    ordering_fields = ['name', 'kind', 'quantity']
    ordering = ['name']


from Tracker.models import Shift, User  # noqa: E402
from Tracker.serializers.csv_import import BaseCSVImportSerializer  # noqa: E402


class _CalendarImportSerializer(BaseCSVImportSerializer):
    """The calendar entries' import: times of day and date-times read as a CSV has them.

    The base importer reads dates only (`2026-12-24`), so a CSV's `2026-12-24 08:00:00`
    — what the export writes, and what a person types for a closure that starts at 8 —
    was left unread, and a `09:00:00` time of day reached the model as text, so an
    unchanged file still re-saved every row. These are parsed here, before the row is
    matched, so a natural-key combination that includes a start compares a real value.

    `days_of_week` keeps the model's own format, day numbers joined by commas
    (`0,2,4`, 0=Monday..6=Sunday) — what the API takes and the export writes. A
    number cell (Excel turns `0` into 0) and `;` or space separators are read too;
    anything that isn't a day 0-6 is refused.

    A person (`user`) is named by email. When a row has both the ID column and the
    email, the email wins: it is the column a person edits.
    """

    def _canonical_columns(self, row):
        from django.db import models as dj
        from django.utils import dateparse, timezone as tz
        email = next((v for k, v in row.items()
                      if k.lower() in ('user__email', 'user_email') and v not in (None, '')),
                     None)
        if email is not None:
            row = {k: v for k, v in row.items() if k.lower() != 'user'}
        out = super()._canonical_columns(row)
        model = self.Meta.model
        for name, value in list(out.items()):
            if name == 'days_of_week':
                out[name] = self._days(value)
                continue
            if not isinstance(value, str):
                continue
            try:
                field = model._meta.get_field(name)
            except Exception:
                continue
            text = value.strip()
            parsed = None
            if isinstance(field, dj.DateTimeField):
                try:
                    parsed = dateparse.parse_datetime(text)
                except ValueError:
                    parsed = None
                if parsed is not None and tz.is_naive(parsed):
                    # The plant's clock — what the export writes in. The server's (UTC)
                    # moved every re-imported closure by the plant's UTC offset.
                    parsed = tz.make_aware(parsed, self._tenant_timezone())
            elif isinstance(field, dj.DateField):
                try:
                    parsed = dateparse.parse_date(text)
                except ValueError:
                    parsed = None
            elif isinstance(field, dj.TimeField):
                try:
                    parsed = dateparse.parse_time(text)
                except ValueError:
                    parsed = None
                if parsed is None:
                    raise serializers.ValidationError({name: (
                        f"Couldn't read {value!r} as a time of day. Write it as HH:MM.")})
            if parsed is not None:
                out[name] = parsed
        return out

    @staticmethod
    def _days(value):
        import re
        if value in (None, ''):
            return value
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        text = str(value).strip()
        tokens = [t for t in re.split(r'[,;\s]+', text) if t]
        bad = [t for t in tokens if t not in {'0', '1', '2', '3', '4', '5', '6'}]
        if bad:
            raise serializers.ValidationError({'days_of_week': (
                f"Not a day number: {', '.join(bad)}. Write day numbers joined by commas, "
                "0=Monday..6=Sunday — e.g. 0,2,4.")})
        return ','.join(tokens)


class PlantCalendarExceptionViewSet(TenantScopedMixin, ListMetadataMixin, CSVImportMixin,
                                    DataExportMixin, viewsets.ModelViewSet):
    """CRUD for plant-wide closures — holidays, shutdowns, inventory days. The solver
    blocks every machine and treats operators as absent during these."""
    queryset = PlantCalendarException.unscoped.all()
    serializer_class = PlantCalendarExceptionSerializer
    # No unique key: a name repeats year to year ("Christmas" 2026, 2027), so a row is
    # matched on its name AND start. Moving a closure's start needs its id.
    csv_import_serializer = create_import_serializer_for_model(
        PlantCalendarException, lookup_fields=['id', ('name', 'start_time')],
        base=_CalendarImportSerializer)
    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    filterset_fields = ['kind', 'is_active']
    search_fields = ['name']
    ordering_fields = ['start_time', 'name', 'kind']
    ordering = ['start_time']


class LaborCalendarBlockViewSet(TenantScopedMixin, ListMetadataMixin, CSVImportMixin,
                                DataExportMixin, viewsets.ModelViewSet):
    """CRUD for operator non-working time — PTO / sick / training / meetings / breaks,
    one-off or weekly, company-wide (user null) or per person. Operators only; machines
    keep running (only PlantCalendarException stops machines)."""
    queryset = LaborCalendarBlock.unscoped.all().select_related('user')
    serializer_class = LaborCalendarBlockSerializer
    # A block is ABOUT its person, so the export names them by email — the form the
    # import reads back (the serializer shows only their ID and display name).
    export_extra_paths = frozenset({'user__email'})
    # No unique key. A personal one-off block is its person + kind + start; a weekly
    # one its person + kind + days. Company-wide blocks (no person) are matched by id.
    # `user` is found by email, username or (integer) id.
    csv_import_serializer = create_import_serializer_for_model(
        LaborCalendarBlock,
        lookup_fields=['id', ('user', 'kind', 'start_time'), ('user', 'kind', 'days_of_week')],
        extra_fk_fields={'user': (User, ['email', 'username', 'pk'])},
        base=_CalendarImportSerializer)
    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    filterset_fields = ['kind', 'recurrence', 'user', 'is_active']
    search_fields = ['reason']
    ordering_fields = ['start_time', 'kind', 'recurrence']
    ordering = ['start_time']


class OvertimeWindowViewSet(TenantScopedMixin, ListMetadataMixin, CSVImportMixin,
                            DataExportMixin, viewsets.ModelViewSet):
    """CRUD for additive shop-open time — overtime / extra / weekend shifts, one-off or
    weekly, company-wide. The solver adds these to operator + attended-machine
    availability (plant closures still win)."""
    queryset = OvertimeWindow.unscoped.all().select_related('shift')
    serializer_class = OvertimeWindowSerializer
    # `shift` is found by code, then name — the current version (a new shift version
    # re-points its overtime windows, see services.mes.shifts). No unique key: a
    # one-off window is its shift + first date, a weekly one its shift + days.
    csv_import_serializer = create_import_serializer_for_model(
        OvertimeWindow,
        lookup_fields=['id', ('shift', 'start_date'), ('shift', 'days_of_week')],
        extra_fk_fields={'shift': (Shift, ['code', 'name', 'id'])},
        base=_CalendarImportSerializer)
    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    filterset_fields = ['recurrence', 'shift', 'is_active']
    search_fields = ['reason']
    ordering_fields = ['start_date', 'recurrence']
    ordering = ['start_date']


class VolumeForecastViewSet(TenantScopedMixin, viewsets.GenericViewSet):
    """The volume forecast: expected new builds by part type and month, beyond firm
    orders. Read as a grid (part types down, months across), edited cell by cell or by
    re-importing the sheet. Planning consumes it — see services.planning.forecast."""
    queryset = VolumeForecast.unscoped.all()
    # Writes are cell upserts, not CRUD: a cleared cell archives through change_.
    action_permissions = {
        'set_cells': ['add_volumeforecast', 'change_volumeforecast'],
        'import_sheet': ['add_volumeforecast', 'change_volumeforecast'],
    }
    crud_exempt_actions = {'set_cells', 'import_sheet'}

    @extend_schema(
        parameters=[
            OpenApiParameter('months', OpenApiTypes.INT, required=False,
                             description="Months from the current one (default 24, max 36)."),
        ],
        responses={200: inline_serializer(name='VolumeForecastGrid', fields={
            'months': serializers.ListField(child=serializers.CharField()),
            'rows': inline_serializer(name='VolumeForecastRow', many=True, fields={
                'part_type_id': serializers.CharField(),
                'part_type': serializers.CharField(),
                'erp_id': serializers.CharField(),
                # 'YYYY-MM' -> the forecast, what firm and tentative (RFI) orders due that
                # month already claim of it, and the unclaimed remainder planning adds.
                'cells': serializers.DictField(child=inline_serializer(
                    name='VolumeForecastCell', fields={
                        'forecast': serializers.IntegerField(),
                        'firm': serializers.IntegerField(),
                        'tentative': serializers.IntegerField(),
                        'unclaimed': serializers.IntegerField(),
                        # Wholly inside the demand time fence: shown, not planned.
                        'fenced': serializers.BooleanField(),
                        # Of `unclaimed`, the part the fence holds back (a month
                        # straddling it, pro-rated by days) and the part planned.
                        'fenced_quantity': serializers.IntegerField(),
                        # Orders DUE this month, in full: the true total ordered.
                        'ordered_firm': serializers.IntegerField(),
                        'ordered_tentative': serializers.IntegerField(),
                        # Ordered this month beyond every forecast the window reaches.
                        'over_forecast': serializers.IntegerField(),
                        'planned': serializers.IntegerField(),
                        # Claims that spilled in from a neighbouring month's orders.
                        'claimed_from': inline_serializer(
                            name='VolumeForecastSpill', many=True, fields={
                                'band': serializers.CharField(),
                                'quantity': serializers.IntegerField(),
                                'from_month': serializers.CharField()}),
                    })),
            }),
            # Months wholly inside the demand time fence (YYYY-MM): only orders planned.
            'fenced_months': serializers.ListField(child=serializers.CharField()),
            # The first day outside the fence (the plant's today + the fence in days).
            'fence_ends': serializers.DateField(),
        }),
        },
    )
    @action(detail=False, methods=['get'])
    def grid(self, request):
        from Tracker.services.core.clock import tenant_today
        from Tracker.services.planning.forecast import grid
        try:
            months = max(1, min(36, int(request.query_params.get('months', 24))))
        except ValueError:
            months = 24
        return Response(grid(self.tenant, tenant_today(self.tenant), months))

    @extend_schema(
        request=inline_serializer(name='VolumeForecastCellsInput', fields={
            'cells': inline_serializer(name='VolumeForecastCellInput', many=True, fields={
                'part_type': serializers.UUIDField(),
                'month': serializers.CharField(help_text="YYYY-MM"),
                'quantity': serializers.IntegerField(
                    allow_null=True, min_value=0,
                    help_text="Blank or 0 clears the cell.")})}),
        responses={200: inline_serializer(name='VolumeForecastCellsResult', fields={
            'changed': serializers.IntegerField()}), 400: OpenApiTypes.OBJECT},
    )
    @action(detail=False, methods=['post'], url_path='set-cells')
    def set_cells(self, request):
        """Set forecast cells; all or nothing."""
        from django.db import transaction
        from Tracker.models import PartTypes
        from Tracker.services.planning.forecast import UNCHANGED, parse_month, set_forecast
        cells = request.data.get('cells')
        if not isinstance(cells, list):
            return Response({'detail': 'Send "cells": a list.'}, status=status.HTTP_400_BAD_REQUEST)
        changed = 0
        try:
            with transaction.atomic():
                for c in cells:
                    qty = c.get('quantity')
                    qty = None if qty in (None, '') else int(qty)
                    # Setting a forecast takes the current, live version only — as the
                    # sheet import resolves items; a forecast on a superseded version
                    # matches no order's claims. CLEARING takes any part type, so a
                    # stale row can always be removed.
                    pts = PartTypes.objects.filter(id=c.get('part_type'))
                    if qty:
                        pts = pts.active_current()
                    pt = pts.first()
                    if pt is None:
                        raise ValueError(f"No current part type {c.get('part_type')}")
                    month = parse_month(c.get('month'))
                    if month is None:
                        raise ValueError(f"'{c.get('month')}' isn't a month (YYYY-MM)")
                    if set_forecast(tenant=self.tenant, part_type=pt, month=month,
                                    quantity=qty) != UNCHANGED:
                        changed += 1
        except (ValueError, TypeError, DjangoValidationError) as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'changed': changed})

    @extend_schema(
        request={'multipart/form-data': inline_serializer(
            name='VolumeForecastImportRequest', fields={'file': serializers.FileField()})},
        responses={200: inline_serializer(name='VolumeForecastImportResult', fields={
            'created': serializers.IntegerField(), 'updated': serializers.IntegerField(),
            'unchanged': serializers.IntegerField(), 'cleared': serializers.IntegerField(),
            'errors': serializers.IntegerField(),
            'rows': inline_serializer(name='VolumeForecastImportRow', many=True, fields={
                'row': serializers.IntegerField(), 'item': serializers.CharField(),
                'month': serializers.CharField(),
                'quantity': serializers.IntegerField(allow_null=True),
                'outcome': serializers.CharField(), 'detail': serializers.CharField()})}),
            400: OpenApiTypes.OBJECT},
        description=(
            "Import a forecast sheet (.csv or .xlsx): Item, Month, Quantity, one row per "
            "part type and month. Each row replaces the forecast for the month it names; "
            "months the sheet does not name are left alone. A blank or 0 quantity clears "
            "that month."),
    )
    @action(detail=False, methods=['post'], url_path='import-sheet',
            parser_classes=[parsers.MultiPartParser])
    def import_sheet(self, request):
        upload = request.FILES.get('file')
        if upload is None:
            return Response({'detail': 'Attach the file as "file".'},
                            status=status.HTTP_400_BAD_REQUEST)
        from Tracker.services.planning.forecast import import_forecast
        try:
            result = import_forecast(tenant=self.tenant, file=upload, filename=upload.name)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result)

    @extend_schema(responses={(200, 'text/csv'): OpenApiTypes.STR},
                   description="A blank forecast sheet with one example row.")
    @action(detail=False, methods=['get'], url_path='import-sheet-template')
    def import_sheet_template(self, request):
        from django.http import HttpResponse
        from Tracker.services.planning.forecast import template_csv
        resp = HttpResponse(template_csv(), content_type='text/csv; charset=utf-8')
        resp['Content-Disposition'] = 'attachment; filename="volume_forecast_template.csv"'
        return resp
