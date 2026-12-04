# Engineering

Engineering's slice of [the shop day](../shop-day.md): changing an approved routing
under change control, defining what gets measured, and writing the instruction the
operator follows. Every exercise is on the training shop, and every record it names
is one the training seed creates.

**About 2 hours**, in one sitting. **Before you start:** the [Operator](operator.md)
track helps: you'll write what an operator reads.

!!! warning "On a training instance only"
    Every exercise writes real records: an approved change becomes the routing every
    new work order is built to. See the [training program](../index.md).

## How a session runs

1. **Watch.** Your trainer works the modules on the training instance, saying what
   they look at and why.
2. **Regenerate.** Your trainer puts every exhibit back as it was (below).
3. **Do it with help.** You work the same modules on the same exhibits, with your
   trainer beside you.
4. **Try to break it.** Where a module has a refusal, something the system won't let
   you do, do it on purpose and read what it says. The refusal is part of the
   lesson, not an error.
5. **Alone.** After another regenerate, the [final task](#final-task-observed),
   with your trainer watching and not helping.

**Regenerating** (for the trainer): **Settings** > **Organization** > **Regenerate
demo data**, then type `REGENERATE` to confirm. It needs a Tenant Admin login, appears only
on the training tenant, and replaces **everyone's** work on the instance. It runs in
the background and takes a few minutes; the card stops waiting after five, so if it
hasn't finished by then, reload the page later rather than pressing it again.

## Who you are

| You log in as | When |
|---------------|------|
| **Jordan Reyes**, Engineering, `jordan.eng@demo.ambac.com` | Every module |

Every password is `demo123`.

---

## 1. Your desk

**You will:** read the engineering home page.

Log in as Jordan. Your home page shows **Change control** (requests, orders and
notices in flight), approvals under way, and the documents waiting on approval or due
for review.

**Production** > **Processes** lists the routings with their status: *Approved* is in
force; *Draft* is being worked on. A draft can sit beside the approved version it
will replace: that's the normal working state. Open one from its row's edit icon to
see the routing as a flow of steps, with *Pass* / *Fail* branches leaving each
inspection.

---

## 2. Change an approved routing

**You will:** change the `Injector Build` routing the controlled way, from request to
notice.

An approved routing is locked: *This process is locked.* Changes go through change
control so there's a record of what changed, why, and who agreed.

1. Open `Injector Build`. **Process Actions** (⋮) > **Propose Change**. You get an
   editable draft: *Working draft for PCR-… · DRAFT*. (**Duplicate as Template**
   makes a new routing for a new product, with no change trail: not for revisions.)
2. Turn on **Edit Mode**, select **Wash**, and change its description to add a rinse
   and air-dry. **Save**. Only the draft changes; the approved routing is untouched.

   While you're in the draft, look (don't change anything) at what else a step
   carries:
   - Select **Body Inspection** and open **Advanced**. **Gates** lists every check
     the step runs, each marked *Before start*, *To move on*, or both. Its **First
     piece** gate (*Before start and to move on*) covers *Per work order*, with
     *Pieces in the first piece* 1: the first body started is the first piece, and
     the rest wait for QA's buy-off.
   - Select **Assembly**. In the step panel, **Machines** and **Tooling this step
     needs** list what it runs on and the shared tooling it ties up. They're part
     of the routing too: once a routing is approved, the draft is the only place
     they change.
3. **Submit for approval**: a title, what's changing, why, and the risk. The
   difference from the approved version is captured with the request.
4. **View PCR** shows the request: what's proposed, the in-flight work orders it
   affects, and the changes.
5. **Approve**. This shop runs change control in *Simplified* mode: anyone with change
   approval can approve with one click, the author included. A shop that needs
   signed approval by someone else runs *Regulated* mode.
6. Approving opens a **change order** (*PCO*). **Implement** it and choose what
   happens to work already running: **keep all in-flight work orders on the old
   version**, **migrate them all**, or **migrate selected ones**, with your reason.
   For a wording change, keep running work where it is.
7. The routing's new version is now the approved one; work already started finishes
   on the old one. A **change notice** (*PCN*) is released. Open it and **Close**
   it with the evidence the change took hold: who was briefed, what was checked.

**Implemented the wrong change?** There's no undo. Propose a new change back, the
same way, and name the mistaken PCR in *why*. Both changes stay on the routing's
record, so anyone reading it later sees what happened and when.

---

## 3. Define what's measured

**You will:** add a characteristic to a step.

Definitions are edited in the step, inside a change, so they're versioned with it.
**Data management** > **Measurement Definitions** lists them all and imports or
exports them; editing is on the step.

1. **Propose Change** on `Injector Build` again. In the draft, select **Wash** >
   **Configure measurements**: Wash already records *Bath Temperature*.
2. **Add Measurement**: **Rinse water conductivity**, numeric, unit `µS/cm`, nominal
   `20`, tolerances `30` above and `20` below nominal (so 0 to 50), **Required**.
   **Create**.

Name a characteristic for the feature, not its place on your drawing, and give it a
unit the operator's instrument reads. If it's pass/fail, make it pass/fail.

---

## 4. Write the instruction

**You will:** put the new check where the operator will meet it.

A defined measurement is only asked for where an instruction captures it.

1. Still on the draft's **Wash**, **Edit substeps**. Wash has *Start the wash cycle*
   (marked **Seals the load**) and *Finish the wash cycle*.
2. **Add substep**. Title it **Rinse and dry** and write the instruction: one action
   per substep, in the order it happens.
3. Add a **Measurement** block and link it to **Rinse water conductivity**: the label,
   limits and unit fill in from the definition. **Save draft**.
4. **Operator view** shows what the operator will see, inputs live.
5. **Back to process flow**, **Submit for approval**, approve and implement as in
   module 2. The new version, with *Rinse and dry*, is the one new work orders are
   built to.

---

## 5. A temporary change

**You will:** change the routing for named work orders only, until a date, and take
one back.

A deviation is a change for some jobs, for a while: the grinding wheel is worn until
the new one arrives, so bodies off it get an extra check. Everything else keeps
running to the approved version.

1. **Propose Change** on `Injector Build`. In the draft, change **Body Inspection**'s
   description to add *check the seat for nicks under a 10x loupe*. **Save**.
2. **Submit for approval**, and tick **Temporary change (deviation)**: *Applies only
   to the work orders you name when it is implemented.* Give it an end date: **Ends
   on**, two weeks out. Approve it as in module 2.
3. **Implement** the change order. The picker lists the work orders still in flight,
   with the **Version** each runs on. After module 2 they are all on the version
   before yours, and they can still take the deviation: *each keeps its own version,
   with the change on top*. A row is greyed, with its reason under the WO number,
   where the change doesn't apply cleanly to that version: a step it edits is
   different there.
4. Tick `WO-2024-0042-A`, give your reason, and **Implement (1)**.
5. Open the request again (**Open PCR**). **Temporary change** lists the work orders
   it's in force for, until the date. **Extend…** moves the end date for all of
   them. **Move back to baseline** returns one work order to its own version, the
   one it ran on before.

After the end date, a work order still on the deviation can't proceed until another
change extends it or it moves back.

---

## 6. A routing for a new product

**You will:** add a new part type and give it its own routing.

Change control (modules 2–5) revises a routing that's in force. A new product has no
routing yet, so it starts from a copy instead.

1. **Data management** > **Part Types** > **New Part Type**. **Name** *Unit Injector*, **ERP ID
   Prefix** `UI`, **ERP ID** `UI-200`, and how it's sourced: **Made in-house**.
   **Create part type**.
2. Open `Injector Build`. **Process Actions** (⋮) > **Duplicate as Template**: *Clone
   for a new product (no change trail)*. You get *Injector Build (Copy)*, a draft.
3. Turn on **Edit Mode**. In **Process Settings**, rename it *Unit Injector Build* and
   set **Part Type** to *Unit Injector*. Change the steps the new product needs,
   then **Save**.
4. Read the **Validation Issues** panel before you go further: it names any step
   with no way out and any path that never reaches a terminal step.
5. **Process Actions** > **Approve — Lock for production use**. In *Simplified*
   mode you can approve your own routing. In a *Regulated* shop the item reads
   **Submit for approval** instead: the routing goes to its approvers, and someone
   other than you signs it.

Once it's approved, changing it goes through change control like any other routing.

---

## 7. How long a step takes

**You will:** give the schedule the times it plans with.

The planner's schedule is only as good as the times on each step. A step with none
is planned as taking no time.

1. Open `Injector Build` and select **Wash**. **Timing** reads *15 min setup · 30 min
   per piece*: setup once per batch, cycle for each piece.
2. Times are part of the routing, so they change inside a change: **Process
   Actions** > **Propose Change**, **Edit Mode**, select **Wash**.
3. The **Timing** fields: **Setup**, **Cycle, per piece**, and **Operator
   attention**. Wash needs a person only to load and unload (*Load / unload only*,
   2 min a piece), so the rest of the cycle doesn't tie up the crew. **Needs an
   operator** off is for a cell that runs with nobody.
4. Set **Cycle, per piece** to `25` and **Save**: *Process saved successfully*. The
   draft has the new time; the approved routing keeps 30 until the change is
   approved, and the schedule plans with whichever is in force.

Time a step from the floor, not from the brochure: take the setup and cycle from a
few real runs.

A step with a first piece has one more time: **First-piece buy-off**, how long QA
usually takes to buy it off. **Body Inspection** has 20 minutes, so the schedule runs
the first body, leaves 20 minutes, then the rest, instead of promising the whole lot
from the start. Leave it blank and the wait isn't planned.

---

## 8. A die at its life limit

**You will:** read a tool's life, and bring a worn one back the two controlled ways.

Assembly presses the nozzle into the body with a press-fit die, and a die is good for
so many bodies. The shop has two: **Press-fit Die PF-1** has pressed 5000 bodies,
its hard limit, and **PF-2** has pressed about 1200. Assembly starts as long as one
die is within life, so the floor is running on PF-2. No work starts on PF-1, and no
supervisor can override that.

1. **Data management** > **Equipment**, open **Press-fit Die PF-1**. Its **Life**
   section reads *Press-fit die life — 5000 used · soft 4500 · hard 5000 bodies
   pressed — EXPIRED*.
2. **Extend** opens *Request an extension*: raise the hard limit to `5500`, and say
   why it's safe to run longer. *Extension requested — waiting for approval*. Running past a
   published life takes two people: a QA manager, inspector or another engineer
   approves it, not you.

**Try to break it:** look for the request in your Inbox. Engineering is one of the
groups that approves extensions, but your own request isn't offered to you there
(*You're all caught up!*). On
PF-1's page the approval panel says *You asked for this approval, so someone else
approves it.* Nobody approves their own extension.

3. When a die comes back from refurbishment, it's **Reset** instead: **Reset** on
   the same row, and say what was done (*re-lapped and re-measured*). *Life reset*.
   The row reads *Last reset &lt;date&gt; by Jordan Reyes, at 5000 — re-lapped and
   re-measured*. The count it replaced stays on the record, which is what makes the
   claim of a refurbishment checkable.

---

## 9. What isn't yours

| Not yours | Whose |
|-----------|-------|
| Release a controlled document | Document controller |
| Decide a disposition or approve a CAPA | QA manager |
| Solve the schedule | Planner, production manager |
| Machine eligibility on an approved process | A process change (set it in the draft, with the production manager) |
| Changeovers | Planner, production manager |

---

## Final task — observed

Your trainer regenerates the data, logs you in as Jordan, and says only: *"Body
Inspection needs to check the seat for nicks. Make it so."* Then they watch without
helping:

- propose a change to `Injector Build`
- add a required pass/fail characteristic to Body Inspection and a substep that
  captures it
- submit, approve and implement it, with a reason for what happens to running work
- close the change notice with evidence
- then: *"The wheel's due in a week. Until then, `WO-OPS-02`'s bodies get a loupe
  check at Body Inspection."* Make it a temporary change for that work order only

Your trainer is watching for:

- [ ] You changed the routing through change control, not by duplicating it.
- [ ] The characteristic is named for the feature and captured in a substep.
- [ ] You decided what happens to running work, and said why.
- [ ] The deviation names one work order and ends on a date.

## Recording your qualification

Passing the final task is the assessment. The record is a **training record**, which
your QA manager writes. See [Training Records](../../workflows/quality/training-records.md).
