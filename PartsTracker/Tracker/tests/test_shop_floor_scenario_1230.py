"""The shop floor, end to end in one plant (New York), driven as the floor drives it —
Start Work, first-piece buy-off, DWI capture, complete-step, disposition, hand-off,
clock-out, batch load/seal/complete, rollback, scrap and make-up — never by writing
statuses.

A released job of 6 units on Machine (first piece, a calibrated machine, a training-
gated step) → Inspect (a DWI inspection point) → Oven (a batch: load, seal, complete) →
Final.

After EVERY stage:
- each unit has at most one open visit, and its status agrees with its visits (a unit
  ended has none open; a unit with a started visit hasn't ended);
- nothing has passed a gate it hasn't met: no unit past Machine before the first piece
  was bought off; none past Inspect without a passing decision there; none moved on
  while held;
- lock-step: no lot-mate went past a held unit's step except through a recorded split;
- each unit's traveler shows every visit it has had, in order;
- labor (labor_report) equals each person's worked visit time, breaks out, a
  rolled-back visit not counted as work;
- FPY equals the decided inspection reports (a rework re-inspection is one more);
- the work order and its order follow the units.
Each check fails if it compared nothing. Failures are collected per stage.
"""
from datetime import datetime, time as dtime, timedelta
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.utils import timezone

from Tracker.models import (
    CalibrationRecord, Companies, Equipments, OrderLine, Orders, OrdersStatus, Parts, PartsStatus, PartTypes,
    Processes, ProcessStatus, ProcessStep, QualityReports, Shift, StepEquipmentAffinity, StepExecution, Steps,
    StepTiming, Tenant, TrainingRecord, TrainingRequirement, TrainingType, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase

NY = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")


class _DryRun(Exception):
    """Rolls a probe's savepoint back, carrying what Start Work said."""


def _at(day, h, m=0):
    """A January 2027 working day in the plant (5 = Tuesday)."""
    return datetime(2027, 1, day, h, m, tzinfo=NY).astimezone(UTC)


class ShopFloorScenarioTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.models import OptimizationConfig
        from Tracker.models.scheduling import ReleaseMode
        from Tracker.services.mes.step_gates import set_gates_from_flags
        Tenant.objects.filter(pk=self.tenant_a.pk).update(default_timezone="America/New_York")
        self.tenant_a.refresh_from_db()
        t = self.tenant_a
        OptimizationConfig.objects.update_or_create(tenant=t, defaults={'release_mode': ReleaseMode.MANUAL})
        self.shift = Shift.objects.create(tenant=t, name="Day", code="DSF", start_time=dtime(6, 0),
                                          end_time=dtime(14, 0), days_of_week="0,1,2,3,4", is_active=True)
        User = get_user_model()
        mk = lambda n, **kw: User.objects.create_user(username=n, email=f"{n}@sf.test", password="Sf-pass-12345",
                                                      tenant=t, default_shift=self.shift, **kw)
        self.ann, self.bob, self.qa, self.lead, self.newbie = (mk(n) for n in ("sf-ann", "sf-bob", "sf-qa",
                                                                               "sf-lead", "sf-newbie"))
        # The shipped presets, so a floor action the role can't reach shows as a finding.
        from Tracker.presets import get_preset
        for u in (self.ann, self.bob, self.newbie):
            self.grant_tenant_permissions(u, t, get_preset('operator')['permissions'])
        self.grant_tenant_permissions(self.qa, t, get_preset('qa_inspector')['permissions'])
        self.grant_tenant_permissions(self.lead, t, get_preset('shift_lead')['permissions'])
        # Everyone clocked in for the shift both days (labor is clipped to attendance).
        from Tracker.models import TimeEntry
        for u in (self.ann, self.bob, self.newbie):
            for day in (5, 6):
                TimeEntry.objects.create(tenant=t, user=u, entry_type='SHIFT',
                                         start_time=_at(day, 6), end_time=_at(day, 16))
        self.pt = PartTypes.objects.create(tenant=t, name="ShaftSF", ID_prefix="S")
        self.process = Processes.objects.create(tenant=t, name="ShaftSF", part_type=self.pt,
                                                status=ProcessStatus.APPROVED, is_current_version=True)
        self.machine_step = Steps.objects.create(tenant=t, name="MachineSF", part_type=self.pt)
        self.inspect = Steps.objects.create(tenant=t, name="InspectSF", part_type=self.pt)
        self.oven = Steps.objects.create(tenant=t, name="OvenSF", part_type=self.pt)
        self.final = Steps.objects.create(tenant=t, name="FinalSF", part_type=self.pt, step_type="TERMINAL",
                                          is_terminal=True, terminal_status="COMPLETED")
        for i, st in enumerate((self.machine_step, self.inspect, self.oven, self.final), start=1):
            ProcessStep.objects.create(process=self.process, step=st, order=i, is_entry_point=(i == 1))
            StepTiming.objects.create(tenant=t, step=st, cycle_time_minutes=30)
        # The route, and Inspect's Fail branch back to Machine (where rework goes).
        from Tracker.models import EdgeType, StepEdge
        route = (self.machine_step, self.inspect, self.oven, self.final)
        for a, b in zip(route, route[1:]):
            StepEdge.objects.create(process=self.process, from_step=a, to_step=b, edge_type=EdgeType.DEFAULT)
        StepEdge.objects.create(process=self.process, from_step=self.inspect, to_step=self.machine_step,
                                edge_type=EdgeType.ALTERNATE)
        # Final's undo is the operator's own, inside its window (no approval).
        Steps.objects.filter(pk=self.final.pk).update(rollback_requires_approval=False)
        set_gates_from_flags(self.machine_step, requires_first_piece_inspection=True)
        # The machine: calibrated, the step's one.
        from Tracker.models import EquipmentType
        cnc_type = EquipmentType.objects.create(tenant=t, name="CNC SF", requires_calibration=True)
        self.cnc = Equipments.objects.create(tenant=t, name="CNC-SF", serial_number="CNC-SF", status="IN_SERVICE",
                                             equipment_type=cnc_type)
        StepEquipmentAffinity.objects.create(tenant=t, step=self.machine_step, equipment=self.cnc)
        self.cal = CalibrationRecord.objects.create(tenant=t, equipment=self.cnc, calibration_date=_at(4, 8).date(),
                                                    due_date=_at(4, 8).date() + timedelta(days=90), result='PASS')
        # Machine is training-gated; Ann and Bob are trained, the newbie isn't.
        course = TrainingType.objects.create(tenant=t, name="CNC setup SF")
        TrainingRequirement.objects.create(tenant=t, training_type=course, step=self.machine_step)
        for u in (self.ann, self.bob):
            TrainingRecord.objects.create(tenant=t, user=u, training_type=course, completed_date=_at(4, 8).date())
        # Inspect: one inspection point (pass/fail).
        from Tracker.models import Substep
        self.check = Substep.objects.create(tenant=t, step=self.inspect, order=0, title="Bore check",
                                            is_inspection_point=True)
        # The oven runs loads: a per-batch cure cycle (each load moves on its own).
        from Tracker.models import SubstepScope
        self.final_check = Substep.objects.create(tenant=t, step=self.final, order=0, title="Final check")
        # Optional: a step with work content is never passed through unseen, its only
        # instruction optional or not (N9, ruling 12/30).
        self.cure = Substep.objects.create(tenant=t, step=self.oven, order=0, title="Cure cycle",
                                           scope=SubstepScope.BATCH, is_optional=True)
        self.customer = Companies.objects.create(tenant=t, name="Lakes SF", is_customer=True)
        self.order = Orders.objects.create(tenant=t, name="SF order", company=self.customer,
                                           order_status=OrdersStatus.PENDING)
        self.line = OrderLine.objects.create(tenant=t, order=self.order, line_number=1, part_type=self.pt,
                                             quantity=6, due_date=_at(8, 12).date())
        self.failures = []
        self.breaks = {}       # user id -> [(start, end)]
        self.rolled_back = set()   # visit ids a rollback undid
        self.override_visit = None

    # --- floor actions (the operator-facing services) ---------------------------

    def _now(self, at):
        return mock.patch("django.utils.timezone.now", return_value=at)

    def _visit(self, part, step):
        return StepExecution.objects.open().filter(part=part, step=step).order_by('-visit_number').first()

    def _start(self, part, user, at, *, machine=None, authorizer=None, reason=None):
        from Tracker.services.mes.lifecycle import start_execution
        from Tracker.services.mes.parts import open_visit
        part.refresh_from_db()
        if machine is None and part.step_id == self.machine_step.id:
            machine = self.cnc
        v = self._visit(part, part.step) or open_visit(tenant=self.tenant_a, part=part, step=part.step)
        with self._now(at):
            start_execution(v, user, authorizer=authorizer, reason=reason, machine=machine)
        return v

    def _try_start(self, part, user, at, **kw):
        """Start Work in a savepoint: None if it went ahead (kept), else the refusal."""
        from django.db import transaction
        try:
            with transaction.atomic():
                self._start(part, user, at, **kw)
            return None
        except Exception as e:   # every refusal kind: the point is what it says
            return e

    def _probe(self, part, user, at, **kw):
        """Would Start Work accept it? Nothing kept either way."""
        from django.db import transaction
        try:
            with transaction.atomic():
                err = self._try_start(part, user, at, **kw)
                raise _DryRun(err)
        except _DryRun as d:
            return d.args[0]

    def _complete(self, part, user, at):
        """The operator's Complete: POST complete_step (the lot engine, lock-step)."""
        self.authenticate_as(user, self.tenant_a)
        with self._now(at):
            r = self.client.post(f"/api/Parts/{part.id}/complete_step/")
        if r.status_code != 200:
            raise AssertionError(f"complete_step {part.ERP_id} -> {r.status_code} {r.content[:300]}")
        return r.json()

    def _inspect(self, part, user, at, result):
        from Tracker.services.dwi.operator_capture import submit_substep
        v = self._visit(part, self.inspect)
        with self._now(at):
            submit_substep(substep=self.check, step_execution=v, user=user,
                           captures=[{'node_id': 'bore-verdict', 'kind': 'status', 'status': result}])

    def _here(self, part, step):
        part.refresh_from_db()
        return part.step_id == step.id

    def _soft(self, stage, ok, msg):
        if not ok:
            self.failures.append(f"{stage}: {msg}")

    # --- the invariants --------------------------------------------------------------

    def _check(self, stage, at):
        from Tracker.models import part_status_meaning as meaning
        units = list(Parts.objects.filter(work_order=self.wo, archived=False).order_by('ERP_id'))
        self._soft(stage, units, "no units to check")
        order = {self.machine_step.id: 1, self.inspect.id: 2, self.oven.id: 3, self.final.id: 4}
        fpi_passed = self._fpi_passed()
        for p in units:
            visits = list(StepExecution.objects.filter(part=p).order_by('entered_at', 'visit_number'))
            open_ = [v for v in visits if v.exited_at is None and v.status not in ('COMPLETED', 'SKIPPED',
                                                                                   'CANCELLED', 'ROLLED_BACK')]
            self._soft(stage, len(open_) <= 1, f"{p.ERP_id}: {len(open_)} open visits")
            ended = p.part_status in meaning.ENDED
            started_open = [v for v in open_ if v.started_at]
            self._soft(stage, not (ended and started_open),
                       f"{p.ERP_id}: {p.part_status} with a started visit open at {started_open[0].step.name}"
                       if ended and started_open else "")
            # Gates: past Machine only after the first piece was bought off; past Inspect
            # only with a passing decision there; a held unit hasn't moved on.
            where = order.get(p.step_id, 0)
            if where > 1:
                self._soft(stage, fpi_passed, f"{p.ERP_id} is past Machine before the first piece was bought off")
            if where > 2:
                passed = QualityReports.objects.filter(part=p, step=self.inspect, status='PASS').exists()
                self._soft(stage, passed, f"{p.ERP_id} is past Inspect with no passing decision there")
            # The traveler shows every visit.
            self.authenticate_as(self.lead, self.tenant_a)
            tr = self.client.get(f"/api/Parts/{p.id}/traveler/")
            if tr.status_code == 200:
                entries = tr.json().get('traveler', [])
                shown = {i for e in entries for i in e.get('step_execution_ids', [])}
                missing = [f"{v.step.name}#{v.visit_number} ({v.status})" for v in visits if str(v.id) not in shown]
                self._soft(stage, not missing, f"{p.ERP_id}: traveler leaves out {missing}")
                self.traveler_compared = getattr(self, 'traveler_compared', 0) + len(visits)
                if self.override_visit is not None and p.pk == self.override_visit.part_id:
                    self._soft(stage, any(e.get('training_overrides') for e in entries
                                          if str(self.override_visit.id) in e.get('step_execution_ids', [])),
                               f"{p.ERP_id}: traveler doesn't show the lead's training override")
            else:
                self._soft(stage, False, f"{p.ERP_id}: traveler -> {tr.status_code}")
        # Lock-step: no lot-mate past a held unit's step except through a recorded split.
        held = [p for p in units if p.part_status in meaning.HELD and p.step_id]
        self.lockstep_compared = getattr(self, 'lockstep_compared', 0)
        for h in held:
            for p in units:
                if p.pk == h.pk or p.split_from_lot or h.split_from_lot:
                    continue
                self.lockstep_compared += 1
                self._soft(stage, order.get(p.step_id, 0) <= order.get(h.step_id, 0),
                           f"{p.ERP_id} is at {p.step.name if p.step_id else '-'}, past held {h.ERP_id} "
                           f"({h.step.name}), with no recorded split")
        self._labor_check(stage, at)
        self._fpy_check(stage)
        self._status_check(stage, units)
        self._queue_check(stage, at)

    def _queue_check(self, stage, at):
        """Per operator: the work queue offers exactly what Start Work accepts for them
        (started one after another, as they would), and a refusal or a blocked row
        says why."""
        from collections import Counter
        from django.db import transaction
        from Tracker.models import BatchExecution, part_status_meaning as meaning
        names = {self.machine_step.id: "Machine", self.inspect.id: "Inspect", self.oven.id: "Oven",
                 self.final.id: "Final"}
        for u in (self.ann, self.bob, self.newbie):
            self.authenticate_as(u, self.tenant_a)
            with self._now(at):
                r = self.client.get("/api/WorkQueue/", {"wo": str(self.wo.id)})
            if r.status_code != 200:
                self._soft(stage, False, f"{u.username}: work queue -> {r.status_code}")
                continue
            body = r.json()
            rows = body.get('results', []) if isinstance(body, dict) else body
            offered = {}
            for row in rows:
                if row['work_order'] != str(self.wo.id):
                    continue
                if row['readiness'] == 'blocked':
                    self._soft(stage, (row.get('blocked_reason') or '').strip(),
                               f"{u.username}: a blocked row at {row['step_name']} gives no reason")
                offered[row['step']] = 0 if row['readiness'] == 'blocked' else row['qty_startable']
            accepted, why = Counter(), {}
            try:
                with transaction.atomic():
                    for p in Parts.objects.filter(work_order=self.wo, archived=False).order_by('ERP_id'):
                        if not p.step_id or p.part_status in meaning.ENDED:
                            continue
                        v = self._visit(p, p.step)
                        if v is not None and v.status == 'IN_PROGRESS':
                            continue   # in someone's hands: resumed, not started
                        if BatchExecution.objects.filter(parts=p, step_id=p.step_id,
                                                         completed_at__isnull=True).exists():
                            continue
                        err = self._try_start(p, u, at)
                        if err is None:
                            accepted[str(p.step_id)] += 1
                            continue
                        msg = str(err).strip()
                        why.setdefault(str(p.step_id), f"{type(err).__name__}: {msg[:120]}")
                        self._soft(stage, msg, f"{u.username}: Start Work refused {p.ERP_id} with no reason "
                                                f"({type(err).__name__})")
                    raise _DryRun(None)
            except _DryRun:
                pass
            for step in set(offered) | set(accepted):
                self.queue_compared = getattr(self, 'queue_compared', 0) + 1
                got, n = offered.get(step, 0), accepted.get(step, 0)
                label = names.get(next((k for k in names if str(k) == step), None), step)
                self._soft(stage, got == n,
                           f"{u.username} at {label}: the queue offers {got}, Start Work accepts {n}"
                           + (f" (refused: {why[step]})" if step in why else ""))

    def _fpi_passed(self):
        from Tracker.models import FPIRecord
        return FPIRecord.objects.filter(work_order=self.wo, step=self.machine_step, status='PASSED').exists()

    def _labor_check(self, stage, at):
        from Tracker.services.mes.labor_report import operator_hours
        start = _at(5, 0)
        with self._now(at):
            rows = {r['user_id']: r for r in operator_hours(self.tenant_a, start, at)}
        checked = 0
        for u in (self.ann, self.bob, self.newbie):
            # Time with any visit of theirs running (a load's visits at once count once),
            # inside the clocked shift, breaks out.
            # A visit still open stops counting at the clock-out after it started (16:00).
            def _end(v):
                clock_out = _at(v.started_at.astimezone(NY).day, 16)
                return min(v.exited_at or min(at, clock_out), at)
            # Worked visits (a started one later rolled back was worked), less the time
            # its unit was held: from the disposition opening to its decision (10/29:
            # direct labour excludes hold time).
            from Tracker.models import QuarantineDisposition
            held = {}
            for d in QuarantineDisposition.objects.filter(part__work_order=self.wo):
                held.setdefault(d.part_id, []).append((d.created_at, d.decision_authorized_at or at))
            spans = []
            for v in StepExecution.objects.worked().filter(assigned_to=u, started_at__isnull=False):
                pieces = [(v.started_at, _end(v))]
                for hs, he in held.get(v.part_id, []):
                    pieces = [q for s, e in pieces
                              for q in ((s, min(e, hs)), (max(s, he), e)) if q[1] > q[0]]
                spans += pieces
            spans.sort()
            merged = []
            for s, e in spans:
                if merged and s <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], e)
                elif e > s:
                    merged.append([s, e])
            worked = 0.0
            for s, e in merged:
                for day in (5, 6):
                    cs, ce = max(s, _at(day, 6)), min(e, _at(day, 16))
                    if ce <= cs:
                        continue
                    worked += (ce - cs).total_seconds()
                    for bs, be in self.breaks.get(u.id, []):
                        if bs < ce and cs < be:
                            worked -= (min(ce, be) - max(cs, bs)).total_seconds()
            if worked <= 0:
                continue
            checked += 1
            got = rows.get(u.id, {}).get('direct_hours', 0) or 0
            self._soft(stage, abs(got - worked / 3600) < 0.02,
                       f"{u.username}: labor {got} h, worked visits {worked / 3600:.2f} h")
        if stage[0] >= '3':
            self._soft(stage, checked > 0, "labor compared no one")

    def _fpy_check(self, stage):
        reports = QualityReports.objects.filter(part__work_order=self.wo, archived=False).exclude(status='PENDING')
        if not reports.exists():
            return
        self.authenticate_as(self.qa, self.tenant_a)
        r = self.client.get("/api/dashboard/kpis/")
        if r.status_code != 200:
            self._soft(stage, False, f"kpis -> {r.status_code}")
            return
        decided = reports.exclude(status='REPAIR')
        expect = round(decided.filter(status='PASS').count() / decided.count() * 100, 1) if decided.count() else None
        self._soft(stage, r.json().get('current_fpy') == expect,
                   f"FPY {r.json().get('current_fpy')} != decided reports {expect} "
                   f"({decided.filter(status='PASS').count()}/{decided.count()})")

    def _status_check(self, stage, units):
        from Tracker.models import part_status_meaning as meaning
        self.wo.refresh_from_db()
        self.order.refresh_from_db()
        live = [p for p in units if p.part_status not in meaning.ENDED]
        if live and any(p.step_id and StepExecution.objects.filter(part=p, started_at__isnull=False).exists()
                        for p in units):
            self._soft(stage, self.wo.workorder_status in (WorkOrderStatus.IN_PROGRESS, WorkOrderStatus.ON_HOLD),
                       f"work started, the job reads {self.wo.workorder_status}")
            self._soft(stage, self.order.order_status == OrdersStatus.IN_PROGRESS,
                       f"work started, the order reads {self.order.order_status}")
        if not live:
            self._soft(stage, self.wo.workorder_status == WorkOrderStatus.COMPLETED,
                       f"every unit ended, the job reads {self.wo.workorder_status}")

    # --- the scenario -------------------------------------------------------------------

    def test_the_floor_holds_through_a_job(self):
        import traceback
        try:
            self._scenario()
        except Exception as e:   # a stage that can't go on: reported with what came before it
            where = traceback.extract_tb(e.__traceback__)
            lines = [fr.lineno for fr in where if fr.filename == __file__][1:]
            self.failures.append(f"STOPPED at lines {lines}: {type(e).__name__}: {e}")
        self.assertFalse(self.failures, "\n" + "\n".join(f for f in self.failures if f))

    def _scenario(self):
        from Tracker.models import part_status_meaning as meaning
        from Tracker.services.mes.gates import GateCode, StartRefused
        from Tracker.services.mes.lifecycle import NotQualified
        from Tracker.services.mes.order_line import plan_order_line

        # 1. The job: 6 units planned from the order line — not yet released.
        with self._now(_at(5, 6)):
            self.wo = plan_order_line(self.line, user=self.lead)
        self.units = list(Parts.objects.filter(work_order=self.wo).order_by('ERP_id'))
        self._check("1 planned", _at(5, 6))

        # 2. Start Work: the unreleased job refused; released, the untrained operator
        # refused, then accepted on the lead's override (recorded); a machine past
        # calibration refused; the next piece waits for the first-piece buy-off.
        u1, u2 = self.units[0], self.units[1]
        err = self._probe(u1, self.ann, _at(5, 6, 5))
        self._soft("2", err is not None, "Start Work accepted a unit of a job not released (release mode manual)")
        from Tracker.services.mes.release import release_work_order
        with self._now(_at(5, 6, 6)):
            release_work_order(self.wo, self.lead, override_reason="scenario")
        err = self._probe(u1, self.newbie, _at(5, 6, 7))
        self._soft("2", isinstance(err, NotQualified),
                   f"the untrained operator's start: {type(err).__name__ if err else 'accepted'}, not NotQualified")
        CalibrationRecord.objects.filter(pk=self.cal.pk).update(due_date=_at(4, 8).date())   # lapsed
        err = self._probe(u1, self.ann, _at(5, 6, 8))
        self._soft("2", isinstance(err, StartRefused) and any(b.code == GateCode.EQUIPMENT_DOWN for b in err.blockers),
                   f"past calibration: {err!r}")
        CalibrationRecord.objects.create(tenant=self.tenant_a, equipment=self.cnc, calibration_date=_at(5, 6).date(),
                                         due_date=_at(5, 6).date() + timedelta(days=90), result='PASS')
        self.override_visit = self._start(u1, self.newbie, _at(5, 6, 10), authorizer=self.lead,
                                          reason="First CNC setup, Ann alongside")
        self.override_visit.refresh_from_db()
        auth = self.override_visit.training_authorization or {}
        self._soft("2", (auth.get('override') or {}).get('authorized_by') == self.lead.id,
                   f"the override start recorded no authorisation by the lead: {auth}")
        err = self._probe(u2, self.bob, _at(5, 6, 11))
        self._soft("2", isinstance(err, StartRefused)
                   and any(b.code == GateCode.FIRST_PIECE_PENDING for b in err.blockers),
                   f"a second piece before the buy-off: {err!r}")
        self._check("2 starts", _at(5, 6, 12))

        # 3. The first piece bought off at Machine; the lot runs Machine and moves to
        # Inspect together; one unit FAILS there and is quarantined — the lot waits.
        from Tracker.models import FPIRecord
        from Tracker.services.qms.fpi import pass_fpi
        self._complete(u1, self.newbie, _at(5, 6, 40))
        fpi = FPIRecord.objects.filter(work_order=self.wo, step=self.machine_step).first()
        self._soft("3", fpi is not None, "no first-piece record opened")
        if fpi is not None:
            with self._now(_at(5, 6, 50)):
                pass_fpi(fpi, self.qa, identity_verified=True)
        for k, p in enumerate(self.units[1:]):
            self._start(p, self.bob, _at(5, 7, 10 * k))
            self._complete(p, self.bob, _at(5, 7, 10 * k + 9))
        moved = [p for p in self.units if self._here(p, self.inspect)]
        self._soft("3", len(moved) == 6, f"{len(moved)} of 6 at Inspect after the lot finished Machine: "
                   + str([(p.ERP_id, p.step.name if p.step_id else None, p.part_status) for p in self.units]))
        self._check("3 Machine done", _at(5, 7, 55))
        self.bad = self.units[2]
        for k, p in enumerate(self.units):
            if not self._here(p, self.inspect):
                continue
            self._start(p, self.bob, _at(5, 8, 8 * k))
            self._inspect(p, self.bob, _at(5, 8, 8 * k + 4), "FAIL" if p == self.bad else "PASS")
            p.refresh_from_db()
            if p.part_status != PartsStatus.QUARANTINED and self._here(p, self.inspect):
                self._complete(p, self.bob, _at(5, 8, 8 * k + 6))
        self.bad.refresh_from_db()
        self._soft("3", self.bad.part_status == PartsStatus.QUARANTINED,
                   f"the failed unit reads {self.bad.part_status}, not quarantined; its visits: "
                   + str([(v.step.name, v.visit_number, v.status) for v in
                          StepExecution.objects.filter(part=self.bad).order_by('entered_at')])
                   + "; its reports: "
                   + str(list(QualityReports.objects.filter(part=self.bad).values_list('step__name', 'status'))))
        self._check("3 one failed, the lot waits", _at(5, 9))
        if self.bad.part_status != PartsStatus.QUARANTINED:
            return

        # 4. Nobody loads the oven past the held unit; the lead splits it off (recorded)
        # and the rest move on.
        from Tracker.services.dwi.batch_lifecycle import complete_batch, seal_batch, start_load
        from Tracker.services.mes.splits import split_part_from_lot
        good = [p for p in self.units if p.pk != self.bad.pk]
        at_oven = [p for p in good if self._here(p, self.oven)]
        self._soft("4", not at_oven, f"{len(at_oven)} lot-mates reached the oven past the held unit, no split")
        try:
            with self._now(_at(5, 9, 10)):
                self._probe_load(good)
            self._soft("4", False, "the oven loaded the lot past its held unit, no split")
        except Exception:
            pass
        with self._now(_at(5, 9, 20)):
            split_part_from_lot(part=self.bad, reason='quarantine', user=self.lead,
                                notes="Bore failed; the lot goes on without it")
        self.bad.refresh_from_db()
        self._soft("4", self.bad.split_from_lot, "the split wasn't recorded on the unit")
        said = []
        for p in good:
            if self._here(p, self.inspect):
                said.append(self._complete(p, self.bob, _at(5, 9, 25)))
        at_oven = [p for p in good if self._here(p, self.oven)]
        self._soft("4", len(at_oven) == 5, f"{len(at_oven)} of 5 at the oven after the split: "
                   + str([(p.ERP_id, p.step.name if p.step_id else None, p.part_status) for p in self.units])
                   + f"; Complete said: {said[-1] if said else None}")
        if not at_oven:
            return
        self._check("4 split, the lot moves", _at(5, 9, 30))

        # 5. The oven: Ann loads, breaks, hands the load to Bob, who seals it; the run
        # ends past the shift (14:00); one unit's oven step is rolled back.
        from Tracker.models import TimeEntry
        from Tracker.services.mes.lifecycle import reassign_execution
        with self._now(_at(5, 10, 20)):
            load = start_load(work_order=self.wo, step=self.oven, parts=at_oven, user=self.ann)
        TimeEntry.objects.create(tenant=self.tenant_a, user=self.ann, entry_type='BREAK',
                                 start_time=_at(5, 10, 22), end_time=_at(5, 10, 28))
        self.breaks.setdefault(self.ann.id, []).append((_at(5, 10, 22), _at(5, 10, 28)))
        self._check("5 loaded, a break", _at(5, 10, 29))
        with self._now(_at(5, 10, 30)):
            reassign_execution(self._visit(at_oven[0], self.oven), by=self.lead, to=self.bob,
                               reason="Ann's line moves; Bob runs the oven")
        still_ann = [p.ERP_id for p in at_oven if self._visit(p, self.oven).assigned_to_id != self.bob.id]
        self._soft("5", not still_ann, f"the hand-off left {still_ann} of the load with Ann")
        with self._now(_at(5, 10, 31)):
            self._cure(load, self.bob)
            seal_batch(batch=load, user=self.bob)
        with self._now(_at(5, 14, 30)):
            complete_batch(batch=load, user=self.bob)
        self._check("5 oven done", _at(5, 14, 31))
        from Tracker.services.mes.parts import rollback_part_step
        back = next((p for p in at_oven if self._here(p, self.final)), None)
        self._soft("5", back is not None, "no unit reached Final to roll back")
        if back is not None:
            done = StepExecution.objects.filter(part=back, step=self.oven).order_by('-visit_number').first()
            with self._now(_at(5, 14, 32)):
                res = rollback_part_step(back, self.bob, reason="oven chart missing")
            self._soft("5", res.get('success'), f"rollback refused: {res}")
            if res.get('success') and done is not None:
                self.rolled_back.add(done.id)
        self._check("5 rolled back", _at(5, 14, 33))

        # 6. The held unit: containment, REWORK, back to Machine, re-inspected once, its
        # own oven run. Final for the rest; one scrapped and made up; a calibration
        # lapse refuses the make-up's start.
        from Tracker.models import NCR, QuarantineDisposition
        from Tracker.services.qms.disposition import decide_and_route
        d = QuarantineDisposition.objects.filter(part=self.bad).order_by('-created_at').first()
        self._soft("6", d is not None, "a failed inspection opened no disposition")
        if d is not None and d.ncr_id:
            NCR.objects.filter(pk=d.ncr_id).update(containment_action="Held at the bench.",
                                                   containment_completed_at=_at(6, 6, 30),
                                                   containment_completed_by=self.qa)
            d.refresh_from_db()
        if d is not None:
            with self._now(_at(6, 6, 35)):
                decide_and_route(d, disposition_type="REWORK", authorized_by=self.qa, notes="Re-bore")
        self._soft("6", self._here(self.bad, self.machine_step),
                   f"REWORK left the unit at {self.bad.step}, not Inspect's Fail branch (Machine)")
        self._check("6 rework decided", _at(6, 6, 36))
        if self._here(self.bad, self.machine_step):
            self._start(self.bad, self.ann, _at(6, 7))
            self._complete(self.bad, self.ann, _at(6, 7, 30))
        if self._here(self.bad, self.inspect):
            self._start(self.bad, self.ann, _at(6, 7, 31))
            self._inspect(self.bad, self.ann, _at(6, 7, 35), "PASS")
            if self._here(self.bad, self.inspect):
                self._complete(self.bad, self.ann, _at(6, 7, 38))
        self._soft("6", self._here(self.bad, self.oven), f"the reworked unit is at {self.bad.step}, not the oven")
        self._oven_alone(self.bad, self.ann, _at(6, 7, 40), _at(6, 8, 20))
        if back is not None and self._here(back, self.oven):
            self._oven_alone(back, self.bob, _at(6, 7, 0), _at(6, 7, 45))
        # One unit is dropped at Final before it's finished: scrapped, and made up.
        from Tracker.services.mes.makeup import create_makeup_parts
        from Tracker.services.mes.part_status import scrap_part
        at_final = [p for p in Parts.objects.filter(work_order=self.wo, step=self.final).order_by('ERP_id')
                    if p.part_status not in meaning.ENDED]
        self._soft("6", at_final, "no unit at Final to scrap")
        if at_final:
            with self._now(_at(6, 8, 55)):
                scrap_part(at_final[-1], reason="Dropped at Final", user=self.lead)
                create_makeup_parts(self.wo, user=self.lead)
        for k, p in enumerate(at_final[:-1]):
            self._finish(p, self.bob, _at(6, 9, 5 * k))
        self._check("6 final", _at(6, 9, 40))
        CalibrationRecord.objects.filter(equipment=self.cnc).update(due_date=_at(5, 6).date())   # lapsed
        mu = Parts.objects.filter(work_order=self.wo, is_makeup=True).first()
        self._soft("6", mu is not None, "the scrap made no make-up unit")
        if mu is not None:
            err = self._probe(mu, self.ann, _at(6, 9, 50))
            self._soft("6", isinstance(err, StartRefused), f"the make-up on a lapsed machine: {err!r}")
        self._check("6 scrap, lapse", _at(6, 9, 51))

        # 7. Recalibrated; the make-up runs the route; the job completes and the order
        # follows.
        CalibrationRecord.objects.create(tenant=self.tenant_a, equipment=self.cnc, calibration_date=_at(6, 10).date(),
                                         due_date=_at(6, 10).date() + timedelta(days=90), result='PASS')
        if mu is not None:
            self._start(mu, self.ann, _at(6, 10, 5))
            self._complete(mu, self.ann, _at(6, 10, 35))
            if self._here(mu, self.inspect):
                self._start(mu, self.ann, _at(6, 10, 36))
                self._inspect(mu, self.ann, _at(6, 10, 40), "PASS")
                if self._here(mu, self.inspect):
                    self._complete(mu, self.ann, _at(6, 10, 45))
            self._oven_alone(mu, self.ann, _at(6, 11), _at(6, 12))
            if self._here(mu, self.final) and mu.part_status not in meaning.ENDED:
                self._finish(mu, self.ann, _at(6, 12, 5))
        self._check("7 closed", _at(6, 12, 16))
        self.wo.refresh_from_db()
        self.order.refresh_from_db()
        self._soft("7", self.wo.workorder_status == WorkOrderStatus.COMPLETED,
                   f"every unit through, the job reads {self.wo.workorder_status}")
        self._soft("7", self.order.order_status == OrdersStatus.COMPLETED,
                   f"the job complete, the order reads {self.order.order_status}")
        self._soft("7", self.lockstep_compared > 0, "the lock-step check never had a held unit to compare")
        self._soft("7", getattr(self, 'queue_compared', 0) > 0, "the queue check compared nothing")
        self._soft("7", getattr(self, 'traveler_compared', 0) > 0, "the traveler check compared nothing")

        # 8. After close, a finished unit is dropped at pack-out and scrapped: the ended
        # job covers only the good units it delivered, so the line owes one again and the
        # order is open (12/30 rulings).
        done = Parts.objects.filter(work_order=self.wo, part_status='COMPLETED').order_by('ERP_id').last()
        self._soft("8", done is not None, "no finished unit to drop")
        if done is not None:
            with self._now(_at(6, 13)):
                scrap_part(done, reason="Dropped at pack-out", user=self.lead)
            self.order.refresh_from_db()
            self._soft("8", self.order.order_status == OrdersStatus.IN_PROGRESS,
                       f"a finished unit scrapped after close leaves the line short, "
                       f"the order reads {self.order.order_status}")

    def _probe_load(self, parts):
        """Would the oven load these? Raises its refusal; nothing kept either way."""
        from django.db import transaction
        from Tracker.services.dwi.batch_lifecycle import start_load
        try:
            with transaction.atomic():
                start_load(work_order=self.wo, step=self.oven, parts=parts, user=self.ann)
                raise _DryRun(None)
        except _DryRun:
            pass

    def _oven_alone(self, part, user, start, end):
        from Tracker.services.dwi.batch_lifecycle import complete_batch, seal_batch, start_load
        if not self._here(part, self.oven):
            return
        with self._now(start):
            load = start_load(work_order=self.wo, step=self.oven, parts=[part], user=user)
            self._cure(load, user)
            seal_batch(batch=load, user=user)
        with self._now(end):
            complete_batch(batch=load, user=user)

    def _finish(self, part, user, at):
        """Final: start, the final check recorded, Complete."""
        from Tracker.services.dwi.operator_capture import submit_substep
        v = self._start(part, user, at)
        with self._now(at + timedelta(minutes=2)):
            submit_substep(substep=self.final_check, step_execution=v, user=user, captures=[])
        self._complete(part, user, at + timedelta(minutes=4))

    def _cure(self, load, user):
        """The load's cure cycle recorded (its one batch substep)."""
        from Tracker.services.dwi.operator_capture import submit_substep
        submit_substep(substep=self.cure, batch_execution=load, user=user, captures=[])
