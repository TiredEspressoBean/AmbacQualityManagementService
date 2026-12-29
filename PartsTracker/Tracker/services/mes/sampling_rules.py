"""Which sampling rule set applies — one resolver (batch 61, 9).

The sampling applier, the trigger-state updater, receiving inspection and the quality
gate each picked "the" rule set their own way: receiving's left fallback rule sets in and
had no order (by uuid7 it returned the FALLBACK), the gate also matched the step's part
type (which drops sampling for a step copied to another part type — user decision
2026-10-29: keyed by the step alone), and the trigger state was read once newest-first
and once in no order at all.
"""
from __future__ import annotations


_ANY_SUPPLIER = object()


def primary_ruleset(step, supplier=_ANY_SUPPLIER, *, exact=False):
    """The step's primary (non-fallback) rule set in force: live, active, the highest
    version. For a receiving step, pass its `supplier`: that supplier's own first, else
    the supplier-agnostic one (a lot with no supplier gets the agnostic one). A
    production step passes none. `exact`: that supplier's own only (None = the
    agnostic one) — the plan editor, so per-supplier plans don't collide. None when the
    step has none."""
    from Tracker.models import SamplingRuleSet
    if step is None:
        return None
    base = (SamplingRuleSet.objects  # tenant-safe: .objects auto-scopes; keyed by the step
            .filter(archived=False, step=step, active=True, is_fallback=False)
            .order_by('-version', '-created_at', '-pk'))
    if supplier is _ANY_SUPPLIER:
        return base.first()
    if exact:
        return base.filter(supplier=supplier).first()
    own = base.filter(supplier=supplier).first() if supplier is not None else None
    return own or base.filter(supplier__isnull=True).first()


def active_fallback_state(step, work_order):
    """The step's fallback sampling in force on `work_order` (a SamplingTriggerState),
    the newest triggered, or None."""
    from Tracker.models import SamplingTriggerState
    if step is None or work_order is None:
        return None
    return (SamplingTriggerState.objects  # tenant-safe: .objects auto-scopes; keyed by step + WO
            # Not a trigger whose fallback rules were replaced (archived) since.
            .filter(archived=False, step=step, work_order=work_order, active=True, ruleset__archived=False)
            .order_by('-triggered_at', '-pk').first())
