# Engineering

**You define what the shop builds and how.** Part types, processes, routings,
work instructions, specifications and the limits parts live under.

!!! info "Authoring is the distinguishing permission"
    Most roles *use* master data. Engineering **writes** it. Nearly everything on
    this page is a thing nobody else on the floor can change.

## What you author

| Master data | Where |
|-------------|-------|
| **Part types and their specs** | [Part Types](../admin/setup/part-types.md) |
| **Processes, steps and the routing graph** | [Creating Processes](../admin/processes/creating.md), [Steps](../admin/processes/steps.md) |
| **Measurement definitions and step requirements** | [Measurements](../admin/processes/measurements.md) |
| **Digital work instructions (substeps)** | [DWI Authoring](../workflows/dwi/authoring.md) |
| **Raw materials** | [Supply](../workflows/supply/overview.md#materials) |
| **Work centres** | [Data management](../admin/data/data-management.md) — a work centre groups steps; deleting one is manager-tier |
| **Life limits** | [Life Tracking](../workflows/tracking/life-tracking.md) |
| **SPC control limits** | [SPC](../analysis/spc.md) |

!!! warning "Editing a work centre re-routes work"
    A work centre's **kind** is the surface discriminator — operator queue, QA
    inbox, receiving, outside processing. Changing it moves work to a different
    screen as surely as editing a routing does. It is authoring, not
    configuration.

## Routings are versioned, not edited

A process in use is not changed in place. New versions supersede old ones, and
the old version stays readable because parts were built to it.

!!! danger "Steps are shared across process versions on purpose"
    This is deliberate structural sharing, not a bug to normalise away. It is
    what lets date snapshots resolve. Treat a step as belonging to the process
    family, not to one version of it.

!!! important "Propose Change is how you revise"
    An approved process is **locked**. **Process Actions** > **Propose Change**
    forks an editable Draft and opens a PCR against it. Its *Edit process* page
    shows the fields view-only; documents can still be attached there, but
    **Required training (whole process)** is locked and changes only in a new
    version. **Duplicate as
    Template** copies it for a new product, with no change trail; it is not a
    revision. A Draft sitting beside the Approved version it will replace is the
    normal working state.

See [Processes Overview](../admin/processes/overview.md).

!!! important "A formal change starts in the process editor, not on the Change Control page"
    **Quality → Change control** is the *register* — it lists PCRs, PCOs and PCNs.
    You **raise** one from the process editor: **Propose Change** forks a DRAFT
    process and opens a PCR against it.

    From there each record has its own page with its own actions — a PCR can be
    approved, rejected or cancelled; a PCO authored, approved, linked to affected
    work orders and implemented; a PCN released and closed with evidence.

    An empty register means the tenant has no change records yet, not that the
    feature is missing. See [Change Control](../workflows/change-control/overview.md).

## Cycle times are a planning input, not documentation

An operation the planner has no time for contributes **no load**. The capacity
heatmap then shows free capacity that doesn't exist, and promised dates come out
too optimistic — a planning failure whose cause is a blank field.

The planner looks in this order: the step's **timing**, then measured history,
then the step's **expected duration**. Both the timing and the expected duration
are yours, set on the step in a process draft.

| Solver input | Who sets it, by default |
|--------------|-------------------------|
| A step's **timing** and **expected duration** | **You**, in the process editor. Production Manager and Tenant Admin can also edit timings under Data management |
| **Machine eligibility** — which machines can run a step | Production Manager, Tenant Admin, on a step that isn't yet in an approved process. On an approved process, through a process change |
| **Changeovers** | Production Manager, Tenant Admin, Planner |

!!! warning "Time every step, and settle its machines before approval"
    A step's machines (and the tooling it needs) are part of the process: once
    the process is approved they change only through a process change. So
    before a new routing is approved, time every step and get its machines
    right in the draft, with Production Manager. Capacity Planning names the
    orders that still have operations with no timing at all. See [Scheduling
    Setup](../workflows/scheduling/setup.md).

## Life limits

A life limit is a definition plus its **link to a part type** — and the link *is*
the application. Unlinking stops a harvested component inheriting its core's
accumulated life, and drops a lot's shelf life to the default. So the link
travels with the definition rather than being incidental to it.

Removing a link from the part type page is a soft delete; linking the pair again
revives it.

A definition with a **Tooling type** limits every tool, die or fixture of that
equipment type instead, and one whose unit is **remans** on a core type limits
how many times a unit is remanufactured. You're one of the groups that approves
someone else's request to extend a limit, and that resets life after a
refurbishment. See [Life Tracking](../workflows/tracking/life-tracking.md).

## What you don't hold

| Not yours | Whose |
|-----------|-------|
| **Classify a document** | Document Controller, [QA Manager](qa-manager.md), Tenant Admin |
| **See the secret tier** | Document Controller, Tenant Admin |
| **Approve a disposition, or verify a CAPA** | [QA Manager](qa-manager.md), Tenant Admin |
| **Raise a CAPA** | QA, the leads, Production Manager, Purchasing, Receiving |
| **Author sampling rules** | QA Manager, QA Inspector, Tenant Admin |
| **Solve the schedule** | [Planner](planner.md), Production Manager, Tenant Admin |
| **Delete a work centre** | Manager tier. Refused while steps are still stationed at it — move the steps first |

These are the default groups an organisation starts with. Group permissions can be changed, so check your own in [Roles & Groups](../admin/users/roles.md).

!!! note "Sampling rules are not yours, though SPC limits are"
    The two look like the same kind of quality planning and are split
    deliberately. **SPC control limits** are yours — they describe how a process
    behaves, which is an engineering judgement. **Sampling rules** decide how
    much gets inspected, which is a quality decision, so they sit with QA.

    If a rule is inspecting the wrong amount, that is a conversation with QA
    rather than a field you can edit.

!!! note "You can approve documents — if a template names you"
    There is no separate document-approval permission. You hold the general
    *respond to approval* right, and whether you are asked is decided by the
    approval template: if it names Engineering, by group or by name, you are an
    assigned approver and the **Submit Response** action is yours. If it doesn't,
    nobody can grant it with a permission. See [Document
    Approval](../workflows/documents/approval.md).

!!! note "Releasing work *is* yours"
    You hold `release_workorder`, so you can release, un-release and bulk
    release work orders. What you cannot do is **solve the schedule**, which is
    the Planner's, or clear a hold.

## If you got something wrong

An implemented change has no undo. **Propose a change back** through change
control, naming the mistaken one in its *why*, so both stay on the record. A
temporary change on the wrong work order is undone with **Move back to
baseline**. See [Change Control](../workflows/change-control/overview.md#implemented-by-mistake).

## Next Steps

- [Processes Overview](../admin/processes/overview.md)
- [DWI Overview](../workflows/dwi/overview.md) — work instructions
- [Change Control](../workflows/change-control/overview.md)
- [Scheduling Setup](../workflows/scheduling/setup.md) — what the solver believes
- [Document Controller](document-controller.md) — who releases what you write
