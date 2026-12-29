"""One edit lock for everything the approval system decides or signs off.

The approval system — approval requests and the lifecycle actions (submit, decide,
grant, verify, close, …) — is the only source of truth for a decision. A client
edit (PATCH/PUT/DELETE through the API) must never be a second way to reach one.
Probed 2026-10-12: a PATCH could approve a process, a document or a CAPA, flip a
failed inspection to PASS, and rewrite a verified RCA or a closed CAPA.

Three rules, enforced once in the base viewset (`TenantScopedMixin`):

1. **Under approval, or approved — frozen.** A record with a PENDING or APPROVED
   ApprovalRequest is not edited or deleted. Approved content changes by a new
   revision; pending content by cancelling the request first.
2. **Signed off without an approval request — frozen once final.** `FINAL_WHEN`
   names the state at which each such record is a closed piece of evidence.
3. **Decision fields move only through their action.** `DECISION_FIELDS` may be
   sent unchanged (forms echo them back), never changed.

Services are not affected: they write models directly, and are the decision path.
"""
from __future__ import annotations

from django.contrib.contenttypes.models import ContentType

# model name -> (predicate on the instance, phrase for the refusal)
FINAL_WHEN = {
    # Over by CAPA.is_open's rule (stored or computed closed / cancelled).
    'CAPA': (lambda o: not o.is_open, "closed"),
    # Decided, not merely has a result: effectiveness_result defaults to INCONCLUSIVE,
    # so reading it froze every plan the moment it was created.
    'CapaVerification': (lambda o: o.effectiveness_decided_at is not None, "verified"),
    'RcaRecord': (lambda o: o.root_cause_verification_status == 'VERIFIED', "verified"),
    # The report is the inspector's FINDING — what was measured, by whom, when —
    # and is frozen once recorded. The QA Manager's JUDGEMENT about it (does this
    # need a CAPA?) is not: it's revised as evidence accumulates (Deferred ->
    # promoted when it recurs), so it moves through the `capa-decision` action and
    # capa_decision.py, which this lock deliberately doesn't cover. (The decision is
    # the NCR's now.)
    'QualityReports': (lambda o: o.status != 'PENDING', "recorded as a result"),
    'QuarantineDisposition': (lambda o: o.current_state == 'CLOSED', "closed"),
    'NCR': (lambda o: o.state == 'CLOSED', "closed"),
    'PartApproval': (lambda o: o.status != 'PENDING', "decided"),
    'Documents': (lambda o: o.status in ('APPROVED', 'RELEASED', 'OBSOLETE'), "approved"),
    'Processes': (lambda o: o.status not in ('DRAFT',), "out of draft"),
    'ProcessChangeRequest': (lambda o: o.status != 'DRAFT', "submitted for approval"),
    'TimeEntry': (lambda o: bool(o.approved), "approved"),
}

# model name -> ({fields}, where the decision is made)
DECISION_FIELDS = {
    'Documents': ({'status', 'approved_by', 'approved_at'}, "Submit for approval / Mark obsolete"),
    'Processes': ({'status', 'approved_by', 'approved_at'}, "Submit for approval, or a process change"),
    'CAPA': ({'approval_status', 'verified_by'}, "Request approval and the CAPA verification"),
    'PartApproval': ({'status'}, "Grant / Suspend / Disqualify"),
    'RcaRecord': ({'root_cause_verification_status', 'root_cause_verified_by', 'rca_review_status'},
                  "Submit for review / Approve"),
    'QuarantineDisposition': ({'disposition_type', 'current_state', 'decision_authorized_by'},
                              "Decide / Close"),
    # Open and closed follow its decisions; the CAPA call is the capa-decision action's.
    'NCR': ({'state', 'closed_at', 'capa_decision', 'capa_decided_by'},
            "its decisions, and the CAPA decision"),
    'CapaVerification': ({'effectiveness_result', 'verified_by'}, "Verify"),
    'TimeEntry': ({'approved'}, "a supervisor's approval"),
    'SupplierQualification': ({'status', 'qualified_by'}, "Grant / Suspend / Disqualify"),
}

# model name -> (predicate "decided", {fields the decision rests on},
#                {field: scale, lowest first, that it may still rise on}, phrase)
# Fields an edit may set before the decision and not after it. A concession's
# customer reference is the evidence a Use-as-is or Repair decision is refused
# without; a new decision brings its own through Decide. An NCR's severity decides
# what closing a decision under it demands (containment for Major/Critical): raising it
# only asks more, lowering it once anything is decided dodged the containment check.
def _ncr_decided(ncr) -> bool:
    from Tracker.services.qms.ncr import anything_decided  # the NCR header rule's own test
    return anything_decided(ncr)


DECIDED_FIELDS = {
    'QuarantineDisposition': (
        lambda o: bool(o.disposition_type),
        {'requires_customer_approval', 'customer_approval_received',
         'customer_approval_reference', 'customer_approval_date'},
        {},
        "decided"),
    'NCR': (
        _ncr_decided,
        {'severity'},
        {'severity': ('MINOR', 'MAJOR', 'CRITICAL')},
        "decided"),
    # What a grant covers — who, for what, until when — once granted (directly, without
    # an approval request to freeze it): a PATCH widened an approved supplier's scope or
    # pushed its expiry with no new grant (sibling sweep 12/15, 8). Notes stay editable.
    'SupplierQualification': (
        lambda o: o.status != 'PENDING',
        {'supplier', 'scope_type', 'scope_label', 'part_type', 'effective_date', 'expiry_date'},
        {},
        "granted"),
}

# Models whose record, once DECIDED_FIELDS says decided, isn't deleted either: it ends
# through its own actions.
DELETE_WHEN_DECIDED = {'SupplierQualification': "suspend or disqualify it instead"}


# Fields whose blank on an edit means "keep it" (the serializer drops it), not "clear it".
BLANK_KEEPS = {'QuarantineDisposition': {'customer_approval_date'}}


def _rises(scale, current, value) -> bool:
    return current in scale and value in scale and scale.index(value) >= scale.index(current)

_ACTIVE = ('PENDING', 'APPROVED')

# Where approval is a go-ahead rather than a sign-off of finished content: a
# Critical/Major CAPA is approved at creation so the work may start, then worked.
# Frozen while the approval is pending; editable once approved; frozen at close.
GO_AHEAD_APPROVALS = {'CAPA'}


def _label(instance) -> str:
    for attr in ('artifact_number', 'approval_number', 'capa_number', 'report_number',
                 'disposition_number', 'ncr_number', 'document_number', 'qualification_number',
                 'name', 'file_name'):
        v = getattr(instance, attr, None)
        if v:
            return str(v)
    return f"This {type(instance)._meta.verbose_name}"


def _active_approval(instance):
    from Tracker.models import ApprovalRequest
    if type(instance).__name__ in ('ApprovalRequest', 'ApprovalResponse', 'ApprovalTemplate'):
        return None
    # PENDING first: an open request outranks an older approved one. A live request
    # only: one archived when its object was sent back for a fresh round no longer
    # freezes it (change-control hunt round 2, K8).
    found = list(ApprovalRequest.objects  # tenant-safe: keyed to a tenant-scoped instance
                 .filter(content_type=ContentType.objects.get_for_model(type(instance)),
                         object_id=str(instance.pk), status__in=_ACTIVE, archived=False)
                 .order_by('-requested_at'))
    return next((a for a in found if a.status == 'PENDING'), found[0] if found else None)


def _frozen_reason(instance) -> str | None:
    ar = _active_approval(instance)
    if ar is not None:
        if ar.status == 'PENDING':
            return (f"{_label(instance)} is awaiting approval ({ar.approval_number}); it can't be "
                    "changed while approvers are looking at it. Withdraw the request to edit it.")
        if type(instance).__name__ not in GO_AHEAD_APPROVALS:
            return (f"{_label(instance)} is approved ({ar.approval_number}); approved content "
                    "changes only through a new revision.")
    final = FINAL_WHEN.get(type(instance).__name__)
    if final and final[0](instance):
        return f"{_label(instance)} is {final[1]}, so it can't be edited or deleted."
    return None


def _changed(instance, name, value) -> bool:
    try:
        field = type(instance)._meta.get_field(name)
    except Exception:
        return True
    current = getattr(instance, field.attname, None)
    if current is None or value is None:
        return (current is None) != (value in (None, ''))
    return str(current) != str(value)


# Models whose decision may be recorded as the row is created, by design: a disposition
# decided at creation by someone with decision authority (its serializer checks it); a
# part approval or supplier qualification granted directly.
DECIDED_AT_CREATE = {'QuarantineDisposition', 'PartApproval', 'SupplierQualification'}


def create_refusal(model, data) -> str | None:
    """Why a client may not create a ``model`` row from ``data``: a decision field set to
    anything but its starting value (a CAPA created APPROVED skipped its plan approval; a
    document or process created APPROVED, an RCA created verified, skipped theirs — the
    decision is made through its action, on create as on edit). DECIDED_AT_CREATE aside."""
    if model.__name__ in DECIDED_AT_CREATE:
        return None
    decided = DECISION_FIELDS.get(model.__name__)
    if not decided or not isinstance(data, dict):
        return None
    fields, route = decided
    moved = []
    for name in sorted(fields & set(data)):
        field = model._meta.get_field(name)
        value = data[name]
        start = field.get_default() if field.has_default() else None
        if value in (None, '') and start in (None, ''):
            continue
        if str(value) != str(start):
            moved.append(name)
    if moved:
        return f"{', '.join(moved)} is decided through {route}, not set when creating."
    return None


def edit_refusal(instance, data) -> str | None:
    """Why a client may not apply ``data`` to ``instance``, or None when it may."""
    reason = _frozen_reason(instance)
    if reason:
        return reason
    decided = DECISION_FIELDS.get(type(instance).__name__)
    if decided:
        fields, route = decided
        moved = sorted(f for f in fields & set(data) if _changed(instance, f, data[f]))
        if moved:
            return (f"{', '.join(moved)} on {_label(instance)} is decided through {route}, "
                    "not by editing.")
    after = DECIDED_FIELDS.get(type(instance).__name__)
    if after and after[0](instance):
        _, fields, rising, phrase = after
        keeps = BLANK_KEEPS.get(type(instance).__name__, set())
        moved = sorted(f for f in fields & set(data)
                       if _changed(instance, f, data[f])
                       and not (f in keeps and data[f] in (None, ''))
                       and not (f in rising and _rises(rising[f], getattr(instance, f), data[f])))
        if moved == ['severity']:
            # Worded as the NCR header rule words it (services/qms/ncr.write_header): one message.
            return (f"{_label(instance)} is {instance.get_severity_display()}; "
                    "its severity may only be raised.")
        if moved:
            return (f"{_label(instance)} is {phrase}; {', '.join(moved)} can't change after "
                    "the decision" + (" (severity may only be raised)." if 'severity' in moved else "."))
    return None


def delete_refusal(instance) -> str | None:
    """Why a client may not delete ``instance``, or None when it may."""
    reason = _frozen_reason(instance)
    if reason:
        return reason
    name = type(instance).__name__
    if name in DELETE_WHEN_DECIDED and DECIDED_FIELDS[name][0](instance):
        return (f"{_label(instance)} is {DECIDED_FIELDS[name][3]}; it can't be deleted — "
                f"{DELETE_WHEN_DECIDED[name]}.")
    return None
