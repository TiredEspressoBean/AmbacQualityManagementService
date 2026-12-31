# Moving Parts Forward

Moving parts through production steps is a core operation in uqmes. This guide
covers how parts advance and what to do when they don't.

## Understanding Steps

Parts follow a defined process with sequential steps:

```
[Raw Material] → [Machining] → [Inspection] → [Assembly] → [Final QC] → [Complete]
```

Each step represents a manufacturing operation. Parts must complete each step before moving to the next.

## How Parts Advance

**Parts advance by themselves.** There is no "move to next step" button in the
normal flow. Advancement is *event-driven*: it fires whenever a state-changing
event is recorded — a substep completed, a batch sealed, a part split, an
override approved. When the step's requirements are satisfied, the parts move.

So the way to move a part forward is to **do and record the work at its current
step**.

### Working a step

1. Navigate to **Production** > **Work orders**
2. Open your work order
3. Click **Start Work** and check the parts you'll work on
   (see [Running Work Instructions](../dwi/running.md))
4. In the step player, record each substep and tap **Confirm & next**
5. On the review screen, tap **Complete step**

### What Happens

- Your entries are recorded against the part with your name and a timestamp
- The part advances if the step's requirements are met
- Progress updates automatically

!!! tip "Lot cohesion"
    By default, parts that have not been split advance **as a cohort** — all
    parts at the same work order and step move together, or none do. A step set
    to advance per part lets each part move on its own gate, and a split part
    always advances on its own as soon as its own requirements clear. This is the usual reason a
    finished part appears stuck: another part in its lot still has work
    outstanding.

!!! warning "Force advance doesn't skip requirements"
    The work order control page has a **Force advance** button for Shift Lead,
    Production Manager, QA Manager and Tenant Admin (`force_advance_part`). It
    moves parts on now, but only if the step's requirements are met, the same
    as any advance:
    one whose requirements aren't is refused, with the reason (*"Substep '…' not
    completed for this part"*, *"QA signoff required but not received"*). That
    holds for a part nobody has started at the step too: it counts as nothing done
    yet. To get past a requirement, complete it or [request a
    bypass](#requesting-a-bypass).

    **Advance lot** is the lot version: the same lead permission
    (`force_advance_part`) and a required reason. It moves every unit of the lot
    on, including units whose work at the step wasn't recorded, and records who
    and why on each move. Other requirements still apply.

    A part that has left (shipped, scrapped, cancelled, dismantled, or sent
    back to a customer unrepaired) can't be moved on or sent to rework at all.
    A shipped one reads *"&lt;part&gt; is Shipped; it can't be moved on —
    receive it as a customer return."* See [Customer
    Returns](../quality/customer-returns.md).

## Quality data on individual parts

Quality data is captured **in the step player**, not from a button on the part.
A substep marked as an inspection point writes an inspection record alongside its
completion record, so recording the result at the step is what creates the
quality record.

To raise something on a part you are not currently running — or on the lot, the
machine, or the process — see [Flagging
Issues](flagging-issues.md).

## Step Requirements

Some steps have requirements that must be met before passing:

### Measurement Requirements

If a step requires measurements, you record them as you run the step:

1. Open the step in the step player
2. Work through the substeps, entering each measurement where it is asked for
3. Complete the step — the values are saved with the completion record

You do not fill in an inspection record to enter measurements. The inspection
record is produced *by* an inspection-point substep when you record its result.

### Decision Points

Some steps have branching based on results:

- **Pass** → Part continues to normal next step
- **Fail** → Part may route to rework or quarantine
- **Measurement-based** → Routing determined by value

!!! warning "A MANUAL decision point waits for a person"
    Not every decision point branches on its own. A decision point set to
    **manual** holds the part until someone chooses the branch — a Shift Lead,
    QA Inspector, QA Manager, Production Manager or Tenant Admin.

    This is the usual reason a part appears stuck at a step with nothing
    obviously wrong with it: nothing failed, the step is simply waiting on a
    decision nobody has made yet.

## Step Transition Details

Each transition records:

| Data | Description |
|------|-------------|
| **Step** | The step the part moved to |
| **Operator** | Who performed the move |
| **Authorised by** | The lead who co-signed a manual routing, when that was someone else |
| **Reason** | Why, for a move that had to be justified (a rollback) |
| **Timestamp** | When it occurred |

## Quarantine

If an issue is found:

1. **Record Inspection** against the part with its status set to **Fail**,
   or change a Pending record to Fail. Either way the part is quarantined
   and goes on an [NCR](../quality/ncrs.md), with a disposition for its
   decision
2. Record the defects on it under **Defects found** (error type, count,
   location, severity), as a work instruction's defect field does during a step.
   They're what set the NCR's severity and feed defect analysis
3. The part enters quarantine

To put several parts on one NCR at once, **Raise NCR** instead: see [Raising
an NCR by hand](../quality/ncrs.md#raising-an-ncr-by-hand).

!!! important "A quarantined part stops where it is"
    A quarantined part can never leave the building. Work can't start on it
    (**Part not quarantined**), and a part quarantined while its step was under
    way can't move on from that step until its disposition is decided
    (**Quarantine hold**). Every step has both unless an engineer removed them.
    See [Quarantine](../quality/quarantine.md).

## Handling Quarantined Parts

For parts already in quarantine:

1. Find the part in the quarantine view
2. Click **Edit Disposition** or **Disposition**
3. Process the disposition
4. Once resolved, part can continue or be scrapped

## Cycle Limits and Escalation

If a part visits the same step too many times (rework cycles):

- System tracks visit count
- If the cap is exceeded, the part takes the step's escalation route (e.g. to
  MRB review)
- If the step has no escalation route, the move is refused and a lead decides
  what happens to the part
- Prevents infinite rework loops

## Batch Processing

A batch step (a wash basket, an oven) works a whole **load** at once, in three
phases: the operator **loads** the parts and does the loading checks, **seals**
the load (the machine runs), then **completes** it with the completion checks.
The parts move on together when the load is completed, not when it's sealed.
See [Batch steps](../dwi/running.md#batch-steps-running-a-load).

Apart from batch steps, parts on a work order that haven't been split also move
on together: a step's finished parts wait for the rest of their lot.

## Sending a part back a step

A part moved on too soon (a step finished before it should have been, a reading
taken with an overdue gauge) is sent back on **WO Control**: tick it and press
**Previous step**, with a required reason. Its last visit is marked **rolled
back**, not deleted, and the part returns to the step it came from on a new visit.
The rest of its lot waits for it, since unsplit parts move together.

The part waits at that step **not started and not assigned**, like any part
arriving there. Whoever works it presses **Start Work**, and the usual start
checks apply to them: the step's repeat-visit rule, training and holds. A
rollback is a correction, so those checks never refuse the rollback itself.

Rolling a step back marks the finished step as **undone**. It stays in the part's
history as worked, with who rolled it back and when, but it no longer counts as
done: it isn't in *completed today*, and it's no longer the last finished step.
The time spent on it still counts as worked time. Any override request still
pending for that visit is cancelled.

The step the part is at now sets **how long** after the part arrived a rollback
can be done directly (15 minutes by default), and whether every rollback needs
approval — which is on by default:

| | What happens |
|---|---|
| Within the step's window, no approval required | Rolled back at once |
| The step requires approval, or the window has passed | A **rollback request** goes to QA instead, and the page says so |

A rollback request lands with the bypass requests (see [Requesting a
bypass](#requesting-a-bypass)), marked *Step Rollback*. **Approving it carries the
rollback out** there and then, so nobody has to press anything again. A refused
request leaves the part where it is.

A **held** part — quarantined, on hold, or waiting for rework — can be sent back
too, and the rollback settles its hold: the part goes back in progress at the
earlier step, waiting to be started, and its open disposition is closed with no decision taken and the
rollback on the record — *"Settled by a rollback from &lt;step&gt; to &lt;step&gt;
by &lt;name&gt;: &lt;reason&gt;"*. The same is true of an operator's **Undo**.

### The wrong part in a shared cycle

When one cycle ran several parts together (a washer load, an oven batch), a part
loaded by mistake is taken out from its own history: open the part on WO Control,
and under the step's *Shared cycle*, **Take this part out**, with a reason. The
cycle stands for the other parts. The part goes back to that step for its own
run, and the reason is kept on the batch.

If the part has already moved on, taking it out steps it back too, so the same
window and approval rules apply. When approval is needed, the request goes to QA,
and you take the part out once it is approved.

## Holding, releasing and correcting parts

A part's status is never set by hand. The work sets it: starting, finishing
and shipping, a failed inspection, an NCR, a disposition. The part's edit
form shows **Status** read-only: *"Changed by the work itself, or from Work
Order Control (scrap, hold, release, correct status)."*

There are four actions for what the work can't do on its own. Each is on the
bar that appears when you tick parts on **WO Control**, and each asks for a
reason, which is recorded with the change:

| Action | What it does | Who has it |
|--------|--------------|------------|
| **Hold…** | Stops the parts where they are (**On hold**) until a lead releases them. Asks *Why is it held?* | Anyone who can change parts (`change_parts`), operators included |
| **Release…** | Ends a hold. *"Each part goes back to the status it had before its hold."* Asks *Why can it go on?* | Shift Lead, Production Manager, QA (`clear_workorder_hold`) |
| **Scrap…** | Scraps the parts. *"This is final. A part with an open disposition is scrapped by that decision instead."* Asks *Why is it scrapped?* | Holders of `change_ncr`: QA, Shift Lead, Production Manager |
| **Correct status…** | Fixes a status that was recorded wrong. Asks *What's wrong with the recorded status?* | Shift Lead, Production Manager, QA Manager (`correct_part_status`) |

A hold is not a quarantine. It says nothing about what is wrong with the part.
When a part is bad, **Raise NCR…** from the same bar instead: see [Raising an
NCR by hand](../quality/ncrs.md#raising-an-ncr-by-hand). Starting work on a
held part is refused: *"&lt;part&gt; is on hold — release the hold before
starting it."*

A step already under way when the hold was placed can still be finished. The
part then stays on hold where it is: *"&lt;part&gt; is on hold. Its work here is
recorded; it moves on when the hold is released."* Where its lot moves
together, the lot waits for it (*Lot held by &lt;part&gt; (on hold)*).
**Release…** then sends it on as finishing the step would have, and the lot
moves with it. Nothing else moves a held part. Force advance, a decision's
routing, an outside-process return and shipping are each refused with
*"&lt;part&gt; is on hold — release the hold first."* Sending it back a step
is the exception: a rollback settles a hold, as below.

To let the rest of a lot move on without a held part, split the held part off
with **Split selection…**. It stays on hold, on its own work order.

Hold and Release are refused:

- while the part has an open disposition: its decision moves it;
- on a reman core: *"&lt;core&gt; is a reman core; its status follows its
  stage."*;
- for Release, when no hold was recorded: *"There's no hold on record to
  release; a lead can correct its status."*

**Scrap…** also works on a finished part, in stock or awaiting pickup, for a
unit damaged after its last step. It is in each part's row menu on WO Control
too, for that one part.

**Correct status…** only moves a part between **Pending**, **In progress**,
**In stock** and **Awaiting pickup**, or to **Cancelled** for a part that
shouldn't exist. *"Cancelled is final. Statuses set by their own action (a
step, an NCR, a shipment) can't be corrected here."* Asking for one of those
is refused, and the refusal names the action that sets it, for example
*"Shipped is set by its own action (shipping), not by hand. Correct it through
that action."* The other refusals:

- *"A cancelled part stays cancelled."*
- *"&lt;part&gt; has an open disposition (&lt;DISP-…&gt;); its status changes
  through that disposition."*
- *"In Progress needs a step."*
- *"&lt;work order&gt; is complete; a unit can't go back to work on it. Rework
  it through an NCR or a new work order."*
- *"&lt;part&gt; has started its step; finish it or roll it back rather than
  set it to Pending."*

Moving a part to stock, awaiting pickup or cancelled ends any visit it had open.

When several parts are ticked, each one is checked on its own. Parts that are
refused are listed with their reasons, and the rest go through.

## Transition Permissions

| Permission | Allows |
|------------|--------|
| `change_parts` | Basic part movement, and **Hold…** |
| `force_advance_part` | **Force advance** on WO Control |
| `clear_workorder_hold` | **Release…** |
| `change_ncr` | **Scrap…** |
| `correct_part_status` | **Correct status…** |

## Troubleshooting

### A part won't advance

Work down these, commonest first:

- **Another part in its lot isn't done.** Unsplit parts move as a cohort unless
  the step advances per part, so a
  finished part waits on its slowest sibling. This is the usual answer.
- **Required captures are missing** — a substep not completed, or a signature
  block unsigned.
- **The step is waiting on a First Piece Inspection** that nobody has bought off.
- **A manual decision point** is waiting for someone to choose the branch.
- **A completion was voided**, so it no longer satisfies its substep — and that
  holds the whole lot. Check the traveler.
- **The part is quarantined** *and* the step blocks on quarantine.
- **The operator isn't qualified** for the step, and nobody has authorised the
  override.

The part's detail page lists what is holding it, under **Blocked at &lt;step&gt;**.

### Requesting a bypass

When a part is held, its detail page shows **Blocked at &lt;step&gt;** — *"The part
can't move on until each of these clears."* Each blocker says whether it can
be bypassed:

- **Request bypass.** Give a reason (*"Why should the part move on anyway?"*).
  Any staff role can ask (`add_stepoverride`).
- **Bypass requested — awaiting QA**, **Bypass approved**, or **Bypass
  refused**. You can ask again after a refusal.
- **No bypass for this block.**

Five kinds of block can be bypassed:

- quarantine
- QA sign-off
- first-piece inspection
- sampling
- an out-of-spec measurement

A bypass clears only the kind of block it was requested for.

These can't:

- **Training.** Use the supervisor override when the work starts.
- **Life limits.** These are checked when work starts, and need an approved
  limit extension. See [Extending a
  limit](life-tracking.md#extending-a-limit).
- **A required step of the work instruction that isn't done**, including a
  measurement not yet taken. Do the step.

Requests land under **Bypass requests**, on the QA inbox and on the QA Manager's
and Tenant Admin's home pages. A holder of `approve_stepoverride` (by default QA
Manager and Tenant Admin) **Approves** or **Refuses**; a refusal needs a reason.
Nobody can decide their own request. Approving a bypass tries to advance the part
straight away. An approved bypass clears its block only until the step's override
expiry, 24 hours by default.

### "No parts at step"

- All parts may have already been passed
- Refresh the page to see current state

### "Insufficient permissions"

Contact your administrator to request appropriate access.

## Next Steps

- [Recording Measurements](measurements.md) - Capture inspection data
- [Part History](part-history.md) - View transition log
- [Flagging Issues](flagging-issues.md) - Report problems
