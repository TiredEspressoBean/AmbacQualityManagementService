# Operator Guide

This guide is for production floor operators who move parts through manufacturing steps and record production data in uqmes.

!!! tip "Practising"
    To work the operator surface against a practice shop, follow the
    [Operator training track](../training/tracks/operator.md).

## Your Role

As an Operator, you:

- Move parts through production steps
- Record measurements and data
- Flag issues when problems occur
- Track work order progress
- Use equipment for operations

## Getting Started

### First-Time Setup

1. Log in with credentials from your admin
2. Review the [Navigation Tour](../getting-started/navigation.md)
3. Familiarize yourself with the Tracker

### Your Main Pages

| Page | Location | Purpose |
|------|----------|---------|
| **Home** | Home | **Your queue** — Up next, Then, In progress, and the scan box |
| **Work Orders** | Production > Work orders | A job's whole picture, when you need it |
| **Inbox** | Personal > Inbox | CAPA tasks and notifications (if assigned) |

## Daily Workflow

### 1. See what is next

**Home is your queue.** It shows **Up next**, **Then** and **In progress**, plus
*See everything ready* — you do not have to be told what to work on, and you do
not start from the Work Orders page. Your own unfinished work leads **Up next**
(**Finish**), then the plan's order; work someone else is holding isn't offered.
Your queue shows only what you can start: a job the planner hasn't released yet, a
step you aren't trained for, or a step whose machines are all down or out of
calibration shows as blocked, with the reason, and offers nothing to start —
exactly what **Start Work** would refuse.
A job waiting on a first piece is offered only for the parts that can start:
its line reads *&lt;n&gt; pcs waiting · &lt;m&gt; can start until QA buys off the
first piece*. A job where none can start isn't offered. When nothing else is
ready, Home says how many are held that way: *&lt;n&gt; jobs waiting on QA to buy
off a first piece.* Your own first piece in progress still leads.

A job that can't start at all (its work order on hold, its machine down or past
calibration, a tool at its life limit, a temporary change that has ended) isn't
offered either. Home counts it as *&lt;n&gt; job blocked*, and the reason shows when
you point at it (e.g. *The work order is on hold.*). When nothing else is ready,
the reasons are listed in the caption. Parts on hold or quarantined aren't
counted as ready to start.

Shift notes and notifications land here too. A note marked **MUST ACKNOWLEDGE**
wants a **Got it** before you start; it is how the last shift talks to you.

Home also keeps you posted without asking anyone:

- **Your first pieces** — one line each while QA has it (*Not seen yet* or *Seen
  by*), then *Passed by*, *Failed by* or *Waived by* for the rest of the day. Three
  show at a time, waiting ones first; **+N more** opens the rest.
- **Today** — the steps you've completed and the parts you've flagged for QA.
- **This week** — beside the clock: hours on shift, on jobs (and rework), and
  entries awaiting a lead's approval.

### 2. Find Your Work Order

**Fastest: use the scan box on Home.** It reads *"Scan or type an ID…"*: scan
a work order, serial, lot or location in your hand and it opens.

It takes more than work orders:

| Scan or type | Opens |
|--------------|-------|
| The **QR code** on any printed label or sheet | Whatever it points at — a part label's opens its work order with that unit ticked, as a serial does |
| A **work order** number | That work order |
| A **serial** on a part or WIP tag | Its work order, with **Start work on parts** open and that unit ticked |
| A **lot number** | That material lot |
| A **location label**'s barcode (it reads `LOC:…`) | That location |

!!! tip "Scan the unit, not the paperwork"
    Scanning the serial ticks the exact unit in Start Work, which is the one
    thing a work-order number can't tell you. On a job with twenty units in flight it is
    the difference between the right part and a plausible one.

Or navigate by hand:

1. Navigate to **Production** > **Work orders**
2. Search or filter to find the work order
3. Click to open the work order detail
4. Review parts at your step

See [Scanning](../workflows/supply/locations.md#scanning) for scanner setup.

### 3. Claim the parts you'll work

From the work order, click **Start Work**. The **Start work on parts** dialog
asks you to check the parts you'll do *in the order you'll do them*, then opens
the step player on the first one.

After you complete a part's step, **the player moves to the next part you
checked automatically** — so you work a batch without going back to the work
order. When you finish the last one, it returns you to the work order.

!!! note "If a part is already claimed"
    Starting a part assigned to someone else raises a gate naming who has it. A
    supervisor can sign in on your screen to reassign it — recorded against
    their name, not yours. That is normal, not an error.

## Moving Parts Forward

**There is no "Pass" button.** Parts advance automatically once the work at a
step is recorded: started, completed, or a work-instruction step recorded on the
unit. A step with no work instructions at all is passed straight through; a batch
step moves units on only when their load completes. Your job is to complete the step; the system handles the
transition.

### Working a Step

Full detail: [Running Work Instructions](../workflows/dwi/running.md).

The step player shows **one substep at a time**:

1. Open the step's substeps for your part
2. Record what the substep asks for — a measurement, a check, a signature
3. Tap **Confirm & next** to seal that substep and move to the next one
4. At the end you get a **review screen** showing everything you recorded —
   jump back to fix anything that looks wrong
5. Tap **Complete step**

Once the step is complete and its requirements are satisfied, the parts move
forward on their own.

!!! tip "Parts move as a lot"
    Parts that have not been split advance together: all parts at the same work
    order and step move on, or none of them do. If parts seem stuck, it is
    usually because one part in the lot still has outstanding work.

!!! note "First Piece Inspection can hold the step"
    If the step has a pending First Piece Inspection, only the first piece's
    parts can start, and they can't move on until it is signed off. Other parts
    are refused at Start Work (*Waiting on: QA to buy off the first piece.*).
    **Complete step** stays put — it commits your captures. A separate sign-off
    button appears next to it for whoever is authorised to buy the first piece
    off.

### Quick Tips

- Complete steps promptly — a lot cannot advance until every part is done
- Never guess a value. If a required substep can't be done, stop and tell your
  supervisor
- Check the review screen before completing; it is the last easy place to fix
  a mistyped measurement

## Recording Measurements

When your step requires measurements:

### Recording Values

Measurements are captured as substeps inside the step player, not from a
separate "Record Measurements" button:

1. Work through the step's substeps until you reach a measurement capture
2. Enter the measured value
3. The system evaluates it against the specification automatically
4. Tap **Confirm & next**

### Reading Pass/Fail

As you enter a value, the capture reads **In spec** or **Out of spec** against
the specification. There is no "near the limit" warning — only those two.

### If a reading is out of spec

1. **Re-measure before you confirm.** Until you tap **Confirm & next**, the value
   is still yours to change
2. If it really is out of spec, confirm it — **do not adjust it to pass**

What happens next depends on the substep:

- At an **inspection point**, confirming an out-of-spec reading fails the
  inspection record, which **quarantines the part and puts it on an NCR, with
  a disposition, by itself**. You do not flag it separately
- Anywhere else, the reading is recorded as process data — it feeds SPC — and
  nothing is quarantined. If you think the part is bad, **tell your lead** or
  raise an NCR on it from the parts list

## Flagging Issues

There is **no Flag button on a part**. Where a problem goes depends on where
you find it:

- **Working the step** — record the result on the inspection-point substep in
  the step player. That writes the inspection record for you.
- **Part already past the step** — tick it in the work order's parts list and
  click **Raise NCR…**, which holds it and records what's wrong. If you only
  need it stopped while someone looks, **Hold…** stops it with your reason,
  and a lead releases it.
- **A machine is down** — on Home, **Report a problem** → **Machine problem**,
  then what's wrong. Your station's machine and your current job are picked for
  you; **Record downtime** marks it down from now. (From a work order:
  **Report…** → **Downtime**.)
- **Bigger than one part** — raise a disposition or a CAPA; **Report…** links
  to both forms.

See [Flagging Issues](../workflows/tracking/flagging-issues.md) for the full
procedure and when to use each.

### If you can't run the job at all

Missing material, a broken fixture or anything else that stops the job: go to
your lead and tell them. There's no button for it on Home.

### When to Flag

- Part doesn't meet visual standards
- Measurement out of tolerance
- Damage discovered
- Process deviation occurred
- Anything that seems wrong

!!! tip "When in Doubt, Flag It"
    It's better to flag a potential issue than let a bad part continue.

## Using Equipment

Where a substep captures equipment, record the gauge or machine you actually
used. It is kept against the measurement, which is what lets quality answer
*"what else did this gauge measure?"* if it later fails a calibration check.

### Calibration — the system handles it, you don't have to remember

A gauge whose calibration is **overdue** or **failed**, that was never
calibrated, or that is out of service **cannot be used to capture a
measurement**. The picker shows it greyed with the reason (*— calibration
overdue since &lt;date&gt;*), and won't let you choose it. Get a gauge that's in
calibration and tell your lead — the gauge is the problem, not your reading.

Nobody can quietly put a failed gauge back into service either: returning
equipment to service is refused until a *passing* calibration is recorded
against it.

## Work Orders

### Viewing Work Order Details

1. Navigate to **Production** > **Work orders**
2. Find your assigned work order
3. See parts by step
4. View work instructions

### Accessing Work Instructions

**The work instructions are the step player.** There is no separate document to
open and follow alongside the job — the substeps you work through *are* the
instruction, and what you record in them is the quality record.

Documents attached to the job — a drawing, a spec, a customer requirement — are
reference material. Useful to consult, but they are not where the procedure
lives.

## First Piece Inspection (FPI)

If FPI is required at your step:

### The Process

1. **Start Work** on the first part. That opens the first piece and calls QA.
   If the step's first piece is several parts (one per fixture nest), the banner
   says how many more can start as part of it; start those too
2. Run each piece's work instruction as normal and **Complete step** — its own
   captures *are* the inspection
3. QA buys it off. There is nothing to submit and nothing queues for review:
   finishing the captures is what makes it ready
4. Once it passes, the rest of the parts can start
5. If the setup changes during the run (a tool change, an offset adjustment, a
   crash, a repair), press **New setup** on the banner and say what changed. The
   next part you start is a new first piece

!!! tip "You don't have to go and find QA"
    Once the first piece is ready, a **Get QA sign-off** button appears beside
    **Complete step**. An authorized inspector signs **at your station** with
    their email and password — you stay logged in, and the buy-off is recorded
    against them.

### While Waiting

- Other parts can't be started until it passes; Start Work says what it's
  waiting on
- QA has been notified; your home page shows whether they've seen it
- Work on another job or step in the meantime

## End of Shift

### What you leave open stays yours

**Each part carries its own record with its own name on it**, so a batch worked
by two people across a shift change is a set of attributed records, not a
transfer. You finish the units you finish; whoever is on next picks up the rest.

A step you **started and didn't finish** is different: it stays in your name,
with what you entered on it saved. Tomorrow, **Resume** brings you back to it.
If someone else needs to finish it tonight, a supervisor takes it over or hands
it on — see [Picking work back up](../workflows/dwi/running.md#picking-work-back-up).
Once you have clocked out, a supervisor sees your open steps marked **Off the
clock**.

### What does matter before you go

- **Complete any step you actually finished.** A lot cannot advance until every
  part in it is done, so an uncompleted step of yours holds up everyone else's.
- **Finish what you can.** Your entries are kept, but nothing is official until
  you tap **Complete step** — the part has not moved, and nothing is on the
  record.
- **Tell your lead about anything you couldn't run**, rather than leaving it for
  the next person to rediscover.

## Common Tasks Quick Reference

| Task | Steps |
|------|-------|
| Move part forward | Complete the step — advancement is automatic |
| Record measurement | Step player → measurement substep → enter value → **Confirm & next** |
| Substep can't be done | Stop and tell your supervisor; required substeps can't be skipped |
| Finish a step | Step player → review screen → **Complete step** |
| Flag issue | In the player: record it on the inspection substep · Otherwise: tick the part → **Raise NCR…** |
| Can't run the job | Tell your lead |
| View instructions | They are the step player's substeps — there is no separate document to open |

## What You CAN'T Do

These are withheld from the Operator role and enforced on the server:

| Not yours | Who holds it |
|-----------|--------------|
| **Approve a disposition** | QA Manager |
| **Sign off a first piece** | Shift Lead, QA Inspector, QA Manager, Production Manager |
| **Resolve a manual decision point** | Shift Lead, QA, Production Manager |
| **Initiate a CAPA** | Shift Lead, QA, Production Manager, Purchasing, Receiving |
| **Verify a CAPA worked** (which is what closes it) | QA Manager |
| **Void a substep completion** | QA Inspector, QA Manager, Tenant Admin |
| **Write a training record** | Shift Lead, QA Manager, Production Manager, Engineering, Document Controller |
| **Release a torn-down core, send it for the customer's authorisation, or complete its teardown by hand** | Shift Lead, Production Manager, Planner, Tenant Admin |
| **Manage users** | Tenant Admin |

These are the default groups an organisation starts with. Group permissions can be changed, so check your own in [Roles & Groups](../admin/users/roles.md).

!!! note "You can do more than you might expect"
    The shared staff base is broad: an Operator **can** create orders and work
    orders, upload documents, record an inspection and raise an NCR. Whether you *should*
    is your shop's procedure, not a permission.

    On a remanufactured core you work its teardown and rebuild steps as usual;
    finishing the teardown route closes the teardown on its own. Releasing the
    torn-down unit is your lead's call: the work order's **Cores** card reads
    *A lead releases it*, and the core's page *Torn down — a lead releases it*.

### If you recorded something wrong

**You cannot void what you recorded, and that is deliberate** — performing the
work and adjudicating the record are different jobs.

- **Before you finish the step**, the review list is the last easy place to fix
  a mistyped measurement. Read down it.
- **After it is recorded**, ask a **QA Inspector** or **QA Manager** to void the
  completion. They record why, the advancement gate ignores the voided row, and
  the part waits until the work is redone.

Nothing is deleted — the original record and the void both stay. See [Voiding a
completion](../workflows/dwi/running.md#voiding-a-completion).

- **The step you just finished needs doing again** — Home shows your last one:
  *Finished … ago: &lt;step&gt; · &lt;part&gt;*. **Undo** sends the part back to that
  step so it can be done again, with your reason kept. It is offered only until
  someone finishes the next step. Past the step's undo window, or where the step
  needs approval, it reads **Undo (needs approval)**: **Send for approval** sends
  a rollback request to QA, and the part moves back once it's approved. This moves the part back; it doesn't erase what you
  recorded — that is still a void, above.
- **Something's wrong with that part** — **Flag** beside it opens *Record
  Inspection* with the part, the step and you as **Detected By** filled in.
- A part moved on too soon **after someone else's step**, the **wrong part loaded
  into a cycle**, or **your clock times are wrong**: tell your shift lead. Those
  corrections are theirs.

Everything that can be put right, and who does it, is on [Putting a Mistake
Right](../workflows/fixing-mistakes.md).

## Troubleshooting

### "Cannot move forward"

Check for:
- Required substeps or measurements not recorded
- A QA sign-off the step needs, not given yet
- FPI required but not passed
- Another part in the lot still has outstanding work — the lot moves together
- A part that failed or is quarantined: *Part held — DISP-… decides it* (or
  *needs a disposition*), with why. QA is called. The part stays at the step,
  holding its lot there. On Home your job reads *Held — DISP-… open*, then
  *Cleared by QA — complete it* once QA lets it carry on: come back and
  **Complete** it. A rework decision needs nothing from you: QA's decision
  routes the part
- *"&lt;substep&gt; was already recorded as &lt;value&gt;; void it and re-capture to
  change it."*: a reading already recorded on this visit can't be changed by
  recording it again. Ask for it to be voided (see [Getting a record
  corrected](../training/tracks/operator.md#10-getting-a-record-corrected))

### "Permission denied"

- You may not have access to this action
- Contact supervisor or admin

### Part not showing

- Check filters on Work Orders page
- Verify correct work order
- Part may be at different step

## Getting Help

- **Your Supervisor**: Process questions, permissions
- **Quality**: Measurement issues, defects
- **IT/Admin**: Login issues, system problems

## Related Documentation

- [Tracker Overview](../workflows/tracking/tracker-overview.md)
- [Moving Parts](../workflows/tracking/moving-parts.md)
- [Recording Measurements](../workflows/tracking/measurements.md)
- [Flagging Issues](../workflows/tracking/flagging-issues.md)
- [First Piece Inspection](../workflows/work-orders/fpi.md)
