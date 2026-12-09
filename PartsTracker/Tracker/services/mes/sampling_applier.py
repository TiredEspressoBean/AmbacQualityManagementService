"""
Sampling rule evaluation. Given a Part, resolves which ruleset applies
(primary or fallback trigger), picks a matching rule, logs the decision.
Re-evaluation of remaining parts in a work order also lives here.
"""
from __future__ import annotations

import random


def inspects(step) -> bool:
    """Is `step` one where a unit is inspected: a sampled step, or a decision taken on
    a quality report or a reading?"""
    return bool(step.sampling_required or (
        step.is_decision_point and step.decision_type in ('QA_RESULT', 'MEASUREMENT')))


def back_from_rework(part, step) -> bool:
    """Has `part` been reworked since its last visit at `step` ended (ever, on a first
    visit)? Any of: a visit to a rework step, a REWORK/REPAIR disposition, a rework
    split of its order, or leaving `step` last time down its fail (ALTERNATE) branch."""
    from Tracker.models import EdgeType, QuarantineDisposition, StepEdge, StepExecution
    last = (StepExecution.objects  # tenant-safe: FK-correlated to a scoped part
            .filter(part=part, step=step, archived=False, exited_at__isnull=False)
            .order_by('-exited_at').first())
    since = last.exited_at if last else None

    def after(qs, field):
        return qs.filter(**{f'{field}__gt': since}) if since else qs

    if after(StepExecution.objects.filter(  # tenant-safe: FK-correlated to a scoped part
            part=part, archived=False, step__step_type='REWORK'), 'entered_at').exists():
        return True
    if after(QuarantineDisposition.objects.filter(  # tenant-safe: FK-correlated to a scoped part
            part=part, archived=False, disposition_type__in=('REWORK', 'REPAIR')),
            'created_at').exists():
        return True
    wo = part.work_order
    if (wo is not None and wo.split_reason == 'REWORK' and wo.split_at
            and (since is None or wo.split_at > since)):
        return True
    return bool(last is not None and last.next_step_id and wo is not None and wo.process_id
                and StepEdge.objects.filter(  # tenant-safe: keyed to a scoped process
                    process_id=wo.process_id, from_step=step, to_step_id=last.next_step_id,
                    edge_type=EdgeType.ALTERNATE).exists())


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
        # unit back from rework is inspected here whatever the rate. The rules below pick
        # first-time units only — and gave a reworked one the same answer as before.
        if inspects(self.step) and back_from_rework(self.part, self.step):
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
            part_status__in=[PartsStatus.PENDING, PartsStatus.IN_PROGRESS],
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
