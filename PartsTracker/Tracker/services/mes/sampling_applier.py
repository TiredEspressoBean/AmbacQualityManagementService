"""
Sampling rule evaluation. Given a Part, resolves which ruleset applies
(primary or fallback trigger), picks a matching rule, logs the decision.
Re-evaluation of remaining parts in a work order also lives here.
"""
from __future__ import annotations
from Tracker.models import part_status_meaning as status_meaning

import random


def inspects(step) -> bool:
    """Is `step` one where a unit is inspected: a sampled step, or a decision taken on
    a quality report or a reading?"""
    return bool(step.sampling_required or (
        step.is_decision_point and step.decision_type in ('QA_RESULT', 'MEASUREMENT')))


def _last_rework(part):
    """(when, finding step id or None) of `part`'s latest rework — a visit to a rework
    step, a REWORK/REPAIR disposition, a rework split of its order, or leaving a step down
    its fail (ALTERNATE) branch — or None. The finding step is where the nonconformance
    was found: the disposition's step, the step left down its fail branch, else the step
    of the latest failed report before the rework."""
    from Tracker.models import (
        EdgeType, QualityReports, QuarantineDisposition, StepEdge, StepExecution,
    )

    def found_before(when):
        fail = (QualityReports.objects  # tenant-safe: FK-correlated to a scoped part
                .filter(part=part, status='FAIL', archived=False, superseded_at__isnull=True,
                        created_at__lte=when)
                .order_by('-created_at').first())
        return fail.step_id if fail else None

    events = []
    for d in QuarantineDisposition.objects.filter(  # tenant-safe: FK-correlated to a scoped part
            part=part, archived=False, disposition_type__in=('REWORK', 'REPAIR')):
        events.append((d.created_at, d.step_id or found_before(d.created_at)))
    visit = (StepExecution.objects  # tenant-safe: FK-correlated to a scoped part
             .filter(part=part, archived=False, step__step_type='REWORK')
             .order_by('-entered_at').first())
    if visit is not None:
        events.append((visit.entered_at, found_before(visit.entered_at)))
    wo = part.work_order
    if wo is not None and wo.split_reason == 'REWORK' and wo.split_at:
        events.append((wo.split_at, found_before(wo.split_at)))
    if wo is not None and wo.process_id:
        alternate = set(StepEdge.objects  # tenant-safe: keyed to a scoped process
                        .filter(process_id=wo.process_id, edge_type=EdgeType.ALTERNATE)
                        .values_list('from_step_id', 'to_step_id'))
        for v in (StepExecution.objects  # tenant-safe: FK-correlated to a scoped part
                  .filter(part=part, archived=False, exited_at__isnull=False,
                          next_step__isnull=False)):
            if (v.step_id, v.next_step_id) in alternate:
                events.append((v.exited_at, v.step_id))
    return max(events, key=lambda e: e[0]) if events else None


def owes_reverification(part, step) -> bool:
    """Is `part` owed its re-verification at `step`? (ISO 9001 8.7.1: corrected output is
    verified; user ruling 2026-12-09.) A reworked unit is inspected ONCE after the
    rework, whatever the rate: at the inspection step that found the nonconformance, on
    its next visit there — or, when no inspection step found it (a hand-raised NCR, a
    calibration escape) or that step isn't on its routing, at the next inspection step it
    reaches. After that inspection, normal sampling resumes: a later, unrelated step
    isn't forced by rework in the unit's history."""
    from Tracker.models import ProcessStep, QualityReports, Steps
    if not inspects(step):
        return False
    rework = _last_rework(part)
    if rework is None:
        return False
    when, finding_id = rework
    finding = Steps.objects.filter(pk=finding_id).first() if finding_id else None  # tenant-safe: pk from a scoped row
    wo = part.work_order
    at_finding = bool(
        finding is not None and inspects(finding) and wo is not None and wo.process_id
        and ProcessStep.objects.filter(process_id=wo.process_id, step_id=finding.pk).exists())
    if at_finding and step.pk != finding.pk:
        return False
    # Verified once already: a decided report since the rework, where it was owed.
    verified = QualityReports.objects.filter(  # tenant-safe: FK-correlated to a scoped part
        part=part, archived=False, superseded_at__isnull=True,
        status__in=('PASS', 'FAIL', 'REPAIR'), created_at__gt=when)
    if at_finding:
        verified = verified.filter(step=finding)
    else:
        verified = verified.filter(step_id__in=_inspection_steps(verified))
    return not verified.exists()


def _inspection_steps(reports):
    """The inspection steps among `reports`' steps."""
    from Tracker.models import Steps
    ids = set(reports.values_list('step_id', flat=True)) - {None}
    return [s.pk for s in Steps.objects.filter(pk__in=ids) if inspects(s)]  # tenant-safe: ids from scoped rows


class SamplingFallbackApplier:
    """
    Queryset-based sampling system for clarity and auditability.

    Evaluates sampling rules using queryset logic instead of hashes.
    Prioritizes readability and audit trail over performance.
    """

    def __init__(self, part):
        self.part = part
        self.work_order = part.work_order
        self.step = part.step
        self.part_type = part.part_type

    def evaluate(self):
        from Tracker.models import SamplingRuleSet, SamplingTriggerState

        if not self.step or not self.part_type:
            return {"requires_sampling": False}

        # Corrected output is verified again (ISO 9001 8.7.1; user ruling 2026-12-09): a
        # reworked unit is inspected once, where it's owed (owes_reverification),
        # whatever the rate. The rules below pick first-time units only — and gave a
        # reworked one the same answer as before.
        if owes_reverification(self.part, self.step):
            return {
                "requires_sampling": True,
                "rule": None,
                "ruleset": None,
                "context": {"reason": "Back from rework: conformity is verified again"},
            }

        # Fallback rules take priority if present
        active_fallback = SamplingTriggerState.objects.filter(archived=False,
            step=self.step,
            work_order=self.work_order,
            active=True
        ).first()

        if active_fallback:
            ruleset = active_fallback.ruleset
            context_info = "Using fallback ruleset"
            ruleset_type = "FALLBACK"
        else:
            # Keyed by the step alone. A step row is shared by every process that uses
            # it — a duplicate's included — and its rule set carries the part type the
            # step was authored for. Matching on the part's type too dropped sampling,
            # silently, for a copy moved to another part type (user decision 2026-10-29).
            ruleset = SamplingRuleSet.objects.filter(archived=False,
                step=self.step,
                active=True,
                is_fallback=False
            ).order_by("version").last()
            context_info = "Using primary ruleset"
            ruleset_type = "PRIMARY"

        if not ruleset:
            return {"requires_sampling": False}

        applicable_rules = ruleset.rules.filter(archived=False).order_by("order")

        for rule in applicable_rules:
            if self._should_sample(rule):
                self._log_sampling_decision(rule, True, ruleset_type, ruleset)
                return {
                    "requires_sampling": True,
                    "rule": rule,
                    "ruleset": ruleset,
                    "context": {"reason": f"{context_info} - matched {rule.rule_type}"}
                }

            if rule.rule_type in ["FIRST_N_PARTS", "LAST_N_PARTS"]:
                self._log_sampling_decision(rule, False, ruleset_type, ruleset)
                return {
                    "requires_sampling": False,
                    "rule": None,
                    "ruleset": ruleset,
                    "context": {"reason": f"{context_info} - excluded by {rule.rule_type}"}
                }

        # Every rule was evaluated and none selected the part. No single rule decided
        # that, so the skip is logged against the ruleset with no rule.
        if applicable_rules.exists():
            self._log_sampling_decision(None, False, ruleset_type, ruleset)

        return {
            "requires_sampling": False,
            "rule": None,
            "ruleset": ruleset,
            "context": {"reason": f"{context_info} - no rules triggered"}
        }

    def _should_sample(self, rule):
        from Tracker.models import Parts

        if not rule.value:
            return False

        qs = Parts.objects.live().filter(
            work_order=self.work_order,
            part_type=self.part_type,
            step=self.step
        ).order_by('created_at', 'id')
        # The part being judged is often not at the step in the database yet: an
        # advance evaluates sampling before it saves the move. Without it in the list
        # EVERY_NTH could never pick it (index() failed -> False) and the counting
        # rules miscounted. Same order as the query: created_at, then id.
        parts = list(qs)
        if self.part not in parts:
            parts.append(self.part)
            parts.sort(key=lambda p: (p.created_at, str(p.id)))
        index = parts.index(self.part)

        if rule.rule_type == "EVERY_NTH_PART":
            return (index + 1) % rule.value == 0

        elif rule.rule_type == "PERCENTAGE":
            # The same per-part hash the substep engine uses, so a part's answer
            # doesn't depend on how many parts are at the step (B8, 2026-10-28).
            from Tracker.services.dwi.sampling_decisions import percentage_selects
            return percentage_selects(self.part.id, rule.id, rule.value)

        elif rule.rule_type == "RANDOM":
            # Deliberately NOT reproducible — an unpredictable spot check. The
            # reproducible option is PERCENTAGE, just above (a per-part hash shared
            # with `services/dwi/sampling_decisions.py`), and the two paths must
            # agree or the same rule means two different things depending on who
            # evaluates it.
            #
            # This used to call `random.seed(part.created_at.timestamp())`, which
            # was wrong twice over. It made RANDOM a slower, lumpier PERCENTAGE —
            # the same part always got the same answer. And `random.seed()` reseeds
            # the PROCESS-WIDE RNG, so every later use of `random` in that worker
            # inherited a seed taken from a part's creation time.
            #
            # `value` is a percentage, 1-100, as it is on the other path.
            return random.random() * 100 < rule.value

        elif rule.rule_type == "FIRST_N_PARTS":
            return index < rule.value

        elif rule.rule_type == "LAST_N_PARTS":
            return index >= len(parts) - rule.value

        elif rule.rule_type == "EXACT_COUNT":
            return self._evaluate_exact_count_rule(rule, parts)

        return False

    def _evaluate_exact_count_rule(self, rule, parts):
        """Select exactly N parts based on created_at timestamp (deterministic)"""
        if rule.value <= 0:
            return False

        all_parts = list(parts)
        if rule.value >= len(all_parts):
            return True

        selected_parts = all_parts[:rule.value]
        return self.part in selected_parts

    def _log_sampling_decision(self, rule, decision, ruleset_type, ruleset):
        from Tracker.models import SamplingAuditLog

        SamplingAuditLog.objects.create(
            part=self.part,
            rule=rule,
            ruleset=ruleset,
            sampling_decision=decision,
            ruleset_type=ruleset_type
        )

    def apply(self):
        if not self.work_order or not self.step:
            return
        self._reevaluate_remaining_parts()

    def _reevaluate_remaining_parts(self):
        from Tracker.models import Parts, PartsStatus

        remaining_parts = Parts.objects.live().filter(
            work_order=self.work_order,
            step=self.step,
            part_type=self.part_type,
            part_status__in=status_meaning.AT_STEP_NOT_DONE,
            id__gt=self.part.id
        )

        updates = []
        for part in remaining_parts:
            evaluator = SamplingFallbackApplier(part)
            result = evaluator.evaluate()

            part.requires_sampling = result.get("requires_sampling", False)
            part.sampling_rule = result.get("rule")
            part.sampling_ruleset = result.get("ruleset")
            part.sampling_context = result.get("context", {})
            updates.append(part)

        Parts.objects.bulk_update(
            updates,
            ["requires_sampling", "sampling_rule", "sampling_ruleset", "sampling_context"]
        )
