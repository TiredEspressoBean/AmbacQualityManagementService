"""Work-queue row DTO — one row per (WorkOrder, Step) with open executions.

Ranked, aggregate view built for the operator home's UP NEXT / THEN tiles and
the shop's queue page. Not tied to a model — the row is computed by
WorkQueueViewSet from the StepExecution grain.
"""
from rest_framework import serializers


class WorkQueueRowSerializer(serializers.Serializer):
    """One ready-or-blocked row on the floor. All fields are read-only projections."""

    work_order = serializers.UUIDField()
    work_order_erp_id = serializers.CharField(allow_null=True)
    step = serializers.UUIDField()
    step_name = serializers.CharField(allow_null=True)
    part_type_name = serializers.CharField(allow_null=True)

    # WorkOrder.priority is IntegerChoices (1=Urgent, 2=High, 3=Normal, 4=Low —
    # lower number = higher priority; the number IS the sort rank).
    priority = serializers.IntegerField(allow_null=True)
    expected_completion = serializers.DateField(allow_null=True)

    # Pieces nobody has started (waiting), and pieces the asker has in progress here —
    # a row with any of the asker's own work leads the queue (finish yours first).
    # Work someone else has in progress, or in their open load, isn't in either.
    qty_ready = serializers.IntegerField()
    qty_mine = serializers.IntegerField()
    # Of the asker's own in-progress pieces: the dispositions holding the quarantined
    # ones, and how many QA has cleared since they were started (use as is / not a
    # nonconformance) — come back and complete those.
    mine_held_dispositions = serializers.ListField(child=serializers.CharField())
    # How many of the asker's in-progress pieces are held (some may have no disposition
    # raised yet — "needs a disposition").
    qty_mine_held = serializers.IntegerField()
    qty_mine_cleared = serializers.IntegerField()
    earliest_entered_at = serializers.DateTimeField(allow_null=True)

    # Earliest planned start for this (WO, step) on the live APS schedule; null
    # when the solver hasn't placed it. Drives the queue's order (scheduled rows
    # lead in planned order) and the "planned HH:MM" hint on the operator home.
    scheduled_start = serializers.DateTimeField(allow_null=True)

    # Which surface this row belongs on. See Documents/WORK_CENTER_DESIGN.md.
    work_center = serializers.UUIDField(allow_null=True)
    work_center_kind = serializers.CharField(allow_null=True)

    # The machine the live schedule assigned this cohort to — lets the floor see (and the
    # queue scope to) the specific station, not just the work center. Null when the step
    # needs no machine or the solver hasn't placed it.
    machine = serializers.UUIDField(allow_null=True)
    machine_name = serializers.CharField(allow_null=True)

    # How many of the waiting pieces the asker may start now — what Start Work accepts
    # from them. Less than qty_ready at a first-piece step whose first piece isn't bought
    # off: only its N pieces may start until it is (user decision 2026-11-11). 0 on a
    # blocked row. Equal to qty_ready otherwise.
    qty_startable = serializers.IntegerField()

    # Readiness bucket: 'blocked' when the asker can start no waiting piece — the WO on
    # hold, ended or not released (manual release), its deviation ended, no machine of
    # the step that can run, a tool it needs at its life limit, the asker not trained
    # for the step, or every waiting part on hold / quarantined / at a life limit
    # (`blocked_reason` says which); 'waiting_fpi' when pieces are waiting but none may
    # start until the first piece is bought off; else 'ready'. Upstream-done is
    # implicit (open executions exist here). qty_ready leaves out parts that can't start.
    readiness = serializers.CharField()
    blocked_reason = serializers.CharField(allow_null=True)
    is_held = serializers.BooleanField()
