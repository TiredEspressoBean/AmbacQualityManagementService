# Teardown

Taking a core apart, recording what came out of it, and deciding what happens to
the unit next.

!!! info "There is no separate disassembly screen"
    A core **is a part**, so teardown is ordinary work at a step, run in the
    operator's step player like any other operation — with the same training
    gates, sampling and quality records. A `/reman/cores/{id}/disassembly` link
    redirects to the core's page. See [Remanufacturing Overview](overview.md).

## Starting

From the core's page:

| Core stage | Button | What it does |
|------------|--------|--------------|
| Received, on no work order | **Start teardown** | Opens a teardown work order and takes you into the runtime |
| Received, on a work order | **Start teardown** | Opens the unit at its step on that work order |
| In disassembly | **Continue teardown** | Reopens the unit at the step it is at |
| In rebuild | **Continue rebuild** | Same, on the rebuild side |

On the work order's **Cores** card the same thing is one button, **Work**, which
opens the unit at the step it is at.

!!! note "Under manual release, starting a teardown needs release rights"
    If your shop releases work by hand, a teardown begins at once only when the
    person starting it can release work orders (`release_workorder`). Without
    that right, the teardown is created and waits for the planner to release it
    before disassembly can start — you're told so (*"Teardown TD-… created —
    waiting for the planner to release it before disassembly can start"*), and
    the runtime doesn't open.

!!! note "Starting several at once"
    From **Remanufacturing > Cores**, tick the cores and use **Start teardown
    batch** in the selection bar. It asks for the **Disassembly process** and
    opens one teardown work order for them. It refuses a core that is already on
    a work order — *"Core … is already linked to a work order"*.

The runtime opens a unit *at a step*, so **Continue teardown** and **Continue
rebuild** need the unit to be on a work order and placed at a step. That is the
normal state once teardown has started.

## Recording what came out

Teardown's reman-specific work is a **harvested component** capture on the
substep. Its rows come from the core type's **disassembly BOM** — the components
that unit is expected to yield — so the capture is a worklist rather than a blank
form.

For each row, record whether the component came out and the grade it came out in.

!!! note "Strict mode is enforced by the server"
    A harvest capture can be set to **strict**, which requires every BOM row to
    be accounted for before the step completes. That is checked server-side, not
    just in the browser, so it holds however the capture is submitted.

Components you record become [harvested components](components.md), each
traceable back to this core.

## How teardown finishes

Teardown normally ends when the unit **reaches the end of its route** in the
operator runtime — the last step is completed and the core moves to
**Disassembled** on its own.

A lead can also close it by hand: **Complete teardown** on the work order's
**Cores** card, for a unit in teardown. It is an override and needs the
`complete_disassembly` permission. The dialog, *Complete &lt;core&gt;'s teardown
by hand*, explains that finishing the route closes it on its own, and that
closing it here opens the unit's exit — rebuild, or harvest to stock — now. A
reason is required (*"Say why the teardown is being completed by hand"*), and it
is kept on the core as a record edit, with who made it. Without the permission,
the card reads *In teardown*.

That is why the stage is trustworthy: either the route was finished, step by
step, or a lead closed it with a recorded reason.

## Deciding the unit's exit

At **Disassembled** the core's part is **On Hold** —
not being worked, and deliberately not schedulable, until someone decides what
happens to it.

Releasing is a lead's decision and needs the `release_core` permission. Without
it, the **Cores** card reads *A lead releases it* and the core's page *Torn down —
a lead releases it*. The buttons are named slightly differently in the two
places:

| Fulfilment | Cores card | Core's page |
|------------|------------|-------------|
| Repair and return | **Release into rebuild** | **Release to rebuild** |
| Exchange | **Rebuild to stock**, **Release to inventory** | **Rebuild to stock**, **Harvest for parts** |

Harvesting asks you to confirm first, since the unit is consumed.

What you are offered depends on how the unit is being fulfilled (named below as
on the **Cores** card):

=== "Repair and return"

    One button: **Release into rebuild**.

    The customer's own unit goes back to the customer, so rebuilding is the only
    exit. There is no harvest option, and the server refuses one — you cannot
    give away a unit that belongs to somebody else.

    Releasing takes you straight into the rebuild, opening the unit at its first
    in-scope operation.

=== "Exchange"

    Two buttons: **Rebuild to stock** and **Release to inventory**.

    The unit belongs to the shop, so both exits are legitimate:

    - **Rebuild to stock** — the normal choice. It is rebuilt and shelved as
      finished goods, **keeping its own identity** rather than becoming an
      anonymous unit.
    - **Release to inventory** — when its body has failed, or cores of this type are
      in surplus. Its usable components become stock in their own right and the
      unit itself ceases to exist.

!!! tip "Harvesting is not scrapping"
    A harvested unit reaches **Dismantled**, which is terminal but is *not*
    counted as something the shop produced — its value went into its components.
    Scrapping says the unit was rejected. Reach for scrap when there was nothing
    worth recovering.

## Waiting on the customer

A unit can be sent to **Awaiting authorisation** when the customer has to approve
work beyond what was sold. That is a lead's deliberate act; nothing sends a unit
there automatically.

**Authorise…** is on the work order's **cores card** and on the core's own page,
and it appears once the unit is **in rebuild** — after release, when the findings
have shown what the job actually needs. In the step player, **Repairs at this
check** offers **Send for the customer's authorisation** when a repair there is
waiting on the customer. Sending, from any of these, needs the
`request_core_authorisation` permission; without it the buttons are not shown.

!!! important "There has to be something to authorise"
    The request is refused when every repair raised on the unit is already
    settled: *"Every repair raised on … is pre-approved or was sold with its
    rebuild level, so there is nothing to authorise."*

    Two ways a repair is already settled, and both are ordinary:

    - it is **pre-approved at the check it hangs off**, so it goes ahead on the
      inspector's finding;
    - its code was **in the rebuild level the customer bought**, so they have
      already paid for it.

    That is the whole idea rather than an obstacle — authorisation exists for
    **over-and-above** work. If everything the unit needs is pre-approved or
    sold, there is no decision for the customer to make and the unit should
    simply proceed.

!!! warning "An exchange unit has no customer to ask"
    Sending one for authorisation is refused: *"… is an exchange unit — it has
    no customer to ask. A lead approves its repairs on the core."* The unit is
    the shop's own, so the decision is the shop's. Approve it in the step
    player instead: **Repairs at this check** › **Approve &lt;code&gt;**, which
    needs the `accept_component` permission.

### Printing the scope for the customer

**Scope for customer** on the core's page prints the over-and-above scope: the
sheet you send the customer so they can decide. It is there while the unit is in
rebuild with something to ask about, and while it is awaiting authorisation.
Choose **Download PDF**, or **Email me** to have it sent to your own inbox.

For each repair waiting on the customer, the sheet lists:

- the repair, by code and name;
- the **work** — the repair operation the unit would go through;
- the **finding behind it** — what teardown or the bench found;
- the **parts needed** — each replacement part, with its part number and
  position where there is one. A repair that reworks the unit's own component
  needs none.

Each item has its own **Authorise** and **Decline** boxes, so the customer can
answer item by item. An item your shop marked *required* says so on the sheet:
declining it returns the unit unrepaired. The sheet also carries the unit's
details (serial, our core number, order, date received, and the rebuild level
ordered), a *decline everything* box, and space for their reference and
signature.

Repairs that are pre-approved or were sold with the rebuild level are not on the
sheet, because they are not the customer's decision. The sheet carries no prices;
price the work in the system you price in.

### Recording the answer

The cores card and the core's page carry **Approved…** and **Declined…** once the
unit is waiting.

- **Approved…** lists each repair waiting on the customer, all ticked. Untick any
  they declined, fill in who answered, how and their reference, and **Record
  answer**. The ticked repairs are approved and work resumes.
- **Declined…** declines the whole unit: it moves to *Scope declined*, and goes
  back unrepaired.

What a declined repair does depends on how your shop set up that repair code
(see [Required or optional](#required-or-optional)):

| The declined repair is | What happens |
|------------------------|--------------|
| **Optional** | The unit is rebuilt without it. It isn't asked about again, its parts leave the kit, and the unit's CoC and packing list list it under *Work declined by the customer* |
| **Required** | The unit can't be rebuilt without it, so the answer declines the unit. The dialog warns before you record it, and the button reads **Record decline** |

**Recorded the wrong answer?** On the core's page, **Correct customer's answer…**
puts the right one on record, with a required reason:

- **Correct the items** — for an approval: re-tick or untick the repairs it
  covered, as the customer actually answered.
- **Correct to declined** — the repairs that answer approved are taken back, and
  the unit moves to *Scope declined*.
- **Correct to approved** — for a decline: the rebuild resumes, and the repairs
  that were waiting are approved.

Both answers and the reason are added to the core's notes. A correction is refused
once work has started on a repair it would take back, or once a declined unit has
gone back to its customer. By then the answer has been acted on.

### Required or optional

Each repair code says whether a customer can decline it and still have the unit
rebuilt. It's your shop's decision, set on the repair code under **When the
customer declines it**: **Required for the rebuild** (the default) means declining
it returns the unit unrepaired; unticked, the repair is optional, and a unit can
be rebuilt without it.

### A customer's lot, together

When a customer sends several units, you can ask about them and record their
answer together. On the work order's **Cores** card, tick the units: their
customer's own units that are in rebuild or awaiting authorisation can be ticked.
A bar above the table then offers, for the units ticked:

- **Scope for customer** — one sheet for the lot: each unit with its items to
  authorise or decline, and on the last page *authorise every item* and a *decline
  everything* box per unit;
- **Send for authorisation** — sends every ticked unit that is in rebuild;
- **Approved…** — a grid of the units against the repairs waiting on them, all
  ticked. Untick what the customer declined, cell by cell, or use **None** under a
  repair to decline it on every unit (**All** puts it back). Units a declined
  required repair sends back are marked before you record it;
- **Declined…** — declines every ticked unit whole.

Who answered, how and their reference are entered once for the lot.

The units have to be one customer's, at the same stage; the bar says so when they
aren't. Each unit gets its own record, exactly as if it had been answered on its
own, so a correction is still made on that unit's page. If any one unit can't take
the action (it has nothing to ask about, say), nothing is done and the message
names that unit. Untick it and try again.

A unit the customer declined outright can go through **Approved…** with the lot:
untick its required repairs and it is declined with the rest recorded. Or record
the two answers separately, the approved units first, then the rest with
**Declined…**.

A **Return** button on the work order's **Cores** card then sends the unit back to
its customer, from either *Rebuilt* or *Scope declined*. It opens the ship dialog
(carrier, tracking, ERP shipper number, expected delivery, notes) and creates a
shipment, so the packing list prints. When the customer has *CoC with every
shipment*, the CoC prints with it for a rebuilt unit; a unit going back
unrepaired gets a returned-as-received note instead. The unit moves to *Returned
to customer* or *Returned unrepaired*, and its return reference is the shipment
number. Return needs `add_customershipment`.

If the unit has no customer recorded, the ship dialog asks for one (**Customer**)
before it will ship.

!!! danger "The authorisation hold cannot be overridden"
    A unit awaiting authorisation cannot be started, captured on, or advanced,
    and **no supervisor override bypasses it**. This is unlike the training
    gate, where a second supervisor can sign in and authorise a start the
    training record doesn't yet cover, with a recorded reason.

    The difference is deliberate: a training gate protects work the shop
    controls, and an authorisation hold protects a decision that is not the
    shop's to make.

## Scrapping a core

**Scrap** is on the core's page, at any stage while the unit is still in the
shop — Received, In Disassembly, Disassembled, In Rebuild, or Awaiting
authorisation. It disappears once a unit has ended.

A reason is required. The stage moves to Scrapped, the condition grade is set to
Scrap, and the part is scrapped with it; the work order closes if nothing else
on it is open.

!!! warning "On a repair-and-return unit, the reason goes to the customer"
    You are scrapping something that belongs to them. The dialog says as much —
    write the reason for that reader, not as a shop note.

Scrapping goes through the core's stage, not the part — as do all of a core's
endings. Nothing writes a core part's status directly.

## Disassembly BOM

What a core type is expected to yield:

| Field | Description |
|-------|-------------|
| **Component** | The component expected |
| **Per core** | How many per core |
| **Fallout %** | The proportion typically unusable |

It drives the teardown capture's rows and feeds component-availability planning.

## Life tracking transfer

When a component is accepted into stock, life-tracking records from the core are
examined, and those applicable to the component type are copied onto the new
part with source `TRANSFERRED`. The core's own records are left as they were.
Accumulated life follows the component rather than being lost with the unit.

## Troubleshooting

### Can't start a teardown

- The core must be at **Received**
- **Start teardown batch** on the **Cores** list refuses a core that is already
  on a work order. Open that core's page instead: its **Start teardown** opens
  the unit at its step on the work order it is on
- Check your permissions

There also has to be a teardown route to put it on. Two config gaps refuse the
start, and neither is something an operator can fix:

- **No disassembly process for that core type** — *"No eligible disassembly
  Process found for core_type X"*. A `Process` has to be approved and flagged as
  a disassembly process. Ask an administrator.
- **More than one, with no default** — the system will not guess. Tick the core
  on the **Cores** list and pick the **Disassembly process** in **Start teardown
  batch**, or have a default set for that core type.

### Nothing happens on "Continue teardown"

The unit is probably not at a step. A core on a work order but never scheduled
has no step to open at, and the runtime needs one to open.

### Component type not found

Component types come from Part Types. Ask an administrator to add it.

!!! danger "Never record a component under a different type"
    Not even temporarily, and not to keep the job moving. The component type is
    what carries life-limit tracking and traceability for the rest of that
    part's service life — a component logged under the wrong type inherits the
    wrong life limit and cannot be found when its real type is recalled or
    superseded.

    Hold the work and get the part type added. A stalled teardown is a
    scheduling problem; a mis-typed component is a traceability failure that
    surfaces years later.

### Life tracking not transferring

Life tracking only transfers where the component type has a `PartTypeLifeLimit`.
Check the definitions apply to that type.

## Next Steps

- [Rebuild](rebuild.md) — what happens to a unit released to rebuild
- [Harvested Components](components.md) — grading, acceptance, and findings
- [Remanufacturing Overview](overview.md) — stages, statuses and fulfilment modes
- [Running Work Instructions](../dwi/running.md) — the runtime teardown runs in
