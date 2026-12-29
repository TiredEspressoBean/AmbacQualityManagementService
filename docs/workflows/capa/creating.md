# Creating a CAPA

This guide covers how to initiate and set up a CAPA investigation.

## Starting a CAPA

### From an NCR

1. Open the [NCR](../quality/ncrs.md)
2. On its **CAPA** card, click **Raise CAPA**
3. The form opens started from the NCR: *"Raised for NCR-… — started from what it
   says; change anything that's wrong."* The **Problem Statement** is what's
   wrong, **Immediate Action** is its containment, and the severity, work order,
   step and (for a one-part NCR) part are filled in. Only empty fields are
   filled
4. Complete the CAPA form and create it. The NCR and its inspection records are
   linked, and the NCR's CAPA decision becomes **CAPA raised**

### From CAPA List

1. Navigate to **Quality** > **CAPAs**
2. Click **New CAPA**
3. Complete the form and click **Create CAPA**
4. Link related records manually

On the list, **Needs My Approval** narrows it to CAPAs waiting on your approval,
and **Severity (Critical First)** sorts Critical, then Major, then Minor.

### From a pattern you spotted

There is **no suggestion engine** — nothing proposes a CAPA to you. Recurring
error types, several NCRs against one part type and worsening trends are all
visible on the dashboard and in [Defect Analysis](../../analysis/defects.md),
but noticing the pattern and deciding it warrants a CAPA is yours.

Once you have narrowed **Defect Records** to the pattern, its **Create CAPA**
opens the form with a drafted problem statement and the failed inspection
records already linked — see [Defect Analysis](../../analysis/defects.md).
Otherwise raise it from the CAPA list and link the records it answers.

## CAPA Form

### Basic Information

| Field | Description | Required |
|-------|-------------|----------|
| **Type** | Corrective, Preventive, Customer Complaint, Internal Audit, Supplier | Yes |
| **Severity** | Critical, Major, Minor | Yes |
| **Problem Statement** | Clear description of the issue | Yes |
| **Due Date** | Target closure date | No |
| **Assigned To** | Responsible person | No |
| **Allow Self-Verification** | Lets the initiator or assignee verify their own work. Only someone with `verify_capa` (by default QA Manager and Tenant Admin) can set it; for anyone else it is disabled — *"Only QA (who can verify CAPAs) can turn this on."* See [Verification](verification.md) | No |

### Problem Definition

The problem is described in two free-text fields, not a structured
questionnaire. There is no discovery date, discovery method, scope, impact or
recurrence-likelihood field — if those matter, write them into the problem
statement.

| Field | Description |
|-------|-------------|
| **Problem Statement** | Clear description of the issue. Say what, where, when and how much here. |
| **Immediate Action** | Containment already taken, in one field. See [Containment Actions](#containment-actions) below. |

### Context Links

Everything else the CAPA knows about the problem is a link to a record that
already exists. All of these are optional:

| Field | Description |
|-------|-------------|
| **Part** | A representative part, if one part shows the problem |
| **Step** | The process step where the issue occurred |
| **Work Order** | The work order involved |
| **Supplier** | Set when the CAPA is raised as a SCAR from receiving; not on this form |
| **Quality Reports** | One or more failed inspection records this CAPA answers. Linking one links its NCR too |
| **Dispositions** | Parts' decisions this CAPA answers. Linking one links its NCR too |

## Deciding *not* to raise one

Not every nonconformance becomes a CAPA, and declining is a recorded decision
rather than silence. On the NCR's **CAPA** card you can record the outcome as:

| Decision | Means |
|----------|-------|
| **No CAPA needed** | This does not warrant corrective action |
| **Deferred** | It might, but not now |

Both demand a **written reason**, and that is the point: ISO 9001 **10.2.1**
asks you to evaluate whether action is needed, and an evaluation nobody wrote
down is indistinguishable from never having looked.

!!! tip "The reason is what an auditor reads"
    A list of NCRs with no CAPA and no explanation is the finding. A list
    with *"single occurrence, contained, supplier notified"* against each one is
    a quality system working. NCRs nobody has decided on are listed on NCR
    Analysis under **Awaiting a CAPA decision**.

Recording the decision needs `initiate_capa`. See [NCRs: CAPA](../quality/ncrs.md#capa).

## Linking Records

Connect related items:

### Inspection records
1. On the create form, under **Linked Inspection Records**, search and select
   the failed inspection records

Each one links its NCR to the CAPA too, and marks that NCR **CAPA raised**. The
CAPA's **Overview** tab lists them under **Linked Inspection Records**, and the
NCRs under **Linked NCRs**, each with its description.


### Parts
1. In the **Part** field, pick a single representative part
2. There is no affected-parts list — if several parts are involved, link their
   inspection records (or raise the CAPA from an NCR that covers them) and name
   the population in the problem statement

### Documents
1. On the **Documents** tab, upload evidence:
   - Photos
   - Test data
   - Customer communications
   - Procedures

An existing document is linked to the CAPA from the document itself: **Edit** >
**Link To**, choose **CAPA** and pick it.

## Assigning the Team

### CAPA Owner
Primary responsible person:

- Drives the investigation
- Ensures timely progress
- Reports status

### Team Members

!!! note "A CAPA has one assignee, not a team roster"
    There is no team-member list with roles. A CAPA carries a single
    **assigned_to** owner.

    To involve other people, create **CAPA tasks** and assign them
    individually — the set of task assignees is what functions as the team.
    See [CAPA Tasks](tasks.md).

## Containment Actions

Containment is recorded as a single **Immediate Action** field on the CAPA —
describe what was done to contain the problem while the root cause is
investigated. It is not a list of separately-tracked action items.

The containment of a particular nonconformance, the one that gates its parts'
decisions, is recorded on its [NCR](../quality/ncrs.md#containment), not here.

If containment needs tracked, assignable work, raise **CAPA tasks** for it.

Typical containment to describe:

- Quarantine suspect material
- Stop production
- Hold shipment
- 100% inspection
- Customer notification

## Setting Timeline

Establish milestones:

| Phase | Typical Timeline |
|-------|------------------|
| Containment | 24-48 hours |
| Root Cause | 1-2 weeks |
| Action Plan | 1 week |
| Implementation | 2-4 weeks |
| Verification | 2-4 weeks |
| Closure | As scheduled |

Due dates drive:

- Dashboard alerts
- Notifications
- Escalations

## Submitting the CAPA

There is no draft state and no separate activation step. **A CAPA is Open the
moment you save it** — `Open` is the default status, and the only statuses are
Open, In Progress, Pending Verification, Closed and Cancelled. If you are not
ready to commit to it, do not create it yet; there is nowhere to park a
half-finished one.

A **Critical** or **Major** CAPA additionally raises an approval request on
creation (its severity's template, else CAPA_APPROVAL), and so does raising an
existing open CAPA to Major or Critical (a closed or cancelled one isn't asked).
A plan already approved stays approved when Major is raised to Critical; lowering
the severity leaves a pending request in place; after a request is withdrawn,
raising the severity again asks again. A CAPA can't be created already approved: approval only comes through its
approval step, whatever a form, import or API call sends. Until it is approved
only containment can be worked; corrective and preventive tasks and the
root-cause analysis wait. The CAPA stays **Open** while the approval is pending or
rejected, and moving it to In Progress is refused: *"This Major CAPA needs QA
Manager approval before work begins; containment can go ahead."* It is not the closure gate — see
[Verification & Closure](verification.md).

## Notifications

These notifications ship with a new CAPA:

| Recipient | Notification |
|-----------|--------------|
| The assignee | `capa.assigned` — in-app and email, on creation and on reassignment |
| QA Managers (Major/Critical only) | Approval request for the CAPA's plan |

Nothing else for a Minor CAPA. Beyond that approval request, no new-CAPA alert
goes to the QA Manager at creation; the QA Manager's CAPA rule is `capa.ready_for_verification`, which
fires later, when the tasks and RCA are complete. Your administrator can add
further rules.

Where email is switched on, the assignee also gets a reminder email that follows
the due date: every 4 weeks while it's more than 4 weeks away, then weekly, every
3 days within 2 weeks, and daily once overdue, stepping through every stage and
following the current due date if it moves, timed in plant days (clock changes
included). A reassigned CAPA reminds the new assignee; a closed, cancelled or
deleted one stops, and so does one with no due date. People removed from the
organisation get no reminders or overdue emails.

## Permissions

| Permission | Allows | Held by |
|------------|--------|---------|
| `initiate_capa` | **Raise** a CAPA | QA Inspector, QA Manager, Shift Lead, Production Manager, Purchasing, Receiving, Tenant Admin |
| `add_capa` | The underlying create right — **not sufficient on its own** | Every staff role |
| `change_capa` | Edit a CAPA, including changing the assignee | Every staff role |

*Held by* is the groups that hold it when an organisation is created. Group permissions can be changed, so check your own in [Roles & Groups](../../admin/users/roles.md).

!!! important "Raising one takes more than the create permission"
    Creating a CAPA checks **both** `add_capa` and `initiate_capa`. Every staff
    role holds the first; only the roles above hold the second.

    So an **Operator** or an **Engineer** can open, read and help fill in a CAPA
    somebody else raised — and cannot raise one. That is deliberate: a CAPA
    commits the shop to root cause analysis, effectiveness verification and an
    audit trail, so starting one is a supervisory act. If you find something
    that warrants it, record the inspection or raise an NCR, and ask a lead or
    QA to raise the CAPA from the NCR.

## Next Steps

- [CAPA Tasks](tasks.md) - Creating action items
- [Verification & Closure](verification.md) - Completing CAPAs
- [CAPA Overview](overview.md) - Process reference
