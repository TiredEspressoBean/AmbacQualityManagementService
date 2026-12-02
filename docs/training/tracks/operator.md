# Operator

The operator's slice of [the shop day](../shop-day.md): starting a shift, finding the
next job, working a step by its instruction, recording what you measure, working a
batch and an assembly, and knowing what to do when something stops you. Every
exercise is on the training shop, and every record it names is one the training seed
creates.

**About 3 hours**, in one sitting. **Before you start:** nothing. This is the first
track for anyone who works on the floor.

!!! warning "On a training instance only"
    Every exercise writes real records: a completed step moves a part on, a reading
    becomes part of its history, and a signature can't be undone. See the [training
    program](../index.md).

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

!!! warning "One trainee per instance at a time"
    Each exercise has one exhibit, and working it uses it up: a finished step can't be
    finished again. Run trainees one at a time, or give each their own instance.

**Regenerating** (for the trainer): **Settings** > **Organization** > **Regenerate
demo data**, then type `REGENERATE` to confirm. It needs a Tenant Admin login, appears only
on the training tenant, and replaces **everyone's** work on the instance. It runs in
the background and takes a few minutes; the card stops waiting after five, so if it
hasn't finished by then, reload the page later rather than pressing it again.

## Who you are

| You log in as | When |
|---------------|------|
| **Mike Rodriguez**, Operator, `mike.ops@demo.ambac.com` | Every module |
| **Casey Cross**, Shift Lead, `casey.dual@demo.ambac.com` | Signs in on your screen when a supervisor is needed |
| **Sarah Chen**, QA Inspector, `sarah.qa@demo.ambac.com` | Corrects a record for you in module 10 |

Every password is `demo123`. Dave Wilson, another operator, appears in the records:
he started the wash load you take over in module 5.

---

## 1. Start of shift

**You will:** clock in and read what your lead left for this shift.

Log in as Mike. Your home page says *Not clocked in*.

1. **Clock in.** Before you start, any note your lead marked *must acknowledge*
   comes up first: Casey has written that Flow Test Stand #2 is down until 10:00.
   Read it and press **Got it**. You can't close it without acknowledging; the
   record keeps your name and the time.
2. **Shift notes** shows the rest of what your lead left. Notes that don't need an
   acknowledgement can be dismissed with **Got it** once read.

**Break**, **Lunch** and **Clock out** are beside the clock. On a break the clock
reads *On break*, with **End break** to come back. **Clock out** ends the shift. If a
step of yours is still running it asks first, because clocking out leaves it open for
the next shift, so finish or hand it over before you go. Its time on the job stops
counting when you clock out. Your lead approves your hours.

On a large screen the clock also shows your week so far: *This week: … on shift · …
on jobs*, with rework and entries awaiting approval when there are any. You don't
clock onto jobs — time on jobs comes from the steps you start and complete, while
you're clocked in. If a clock time is wrong, your lead corrects it.

---

## 2. What's next

**You will:** read your home page and choose your next job.

Your home page is your queue, for the stations you work at. The station box at the
top chooses which: **Wash Line** is your usual station, and **All my stations**
shows everything.

- **Up next**: the job to do now. Your own work in progress comes first (its button
  reads **Finish**, not **Start**, with *N pcs you started*); then what the plan has
  next, by planned start; then anything unplanned, by priority, due date and how
  long it has waited. Work someone else is holding is never offered to you.
- **Then**: the jobs behind it; one with your work in it reads *N yours in progress*.
- **In progress**: a job you started and haven't finished. **Resume** takes you back;
  with more than one open, it asks which — **Pick up where you left off**.
- **Scan**: type or scan a work order, serial, lot or location.

Above the tiles, an orange line for each **first piece** of yours waiting on QA:
*&lt;step&gt; · &lt;part&gt; · first piece sent … ago*, with *Not seen yet* or *Seen by
&lt;name&gt;*. Once QA decides, it turns grey and reads *Passed by*, *Failed by* or
*Waived by*, until the end of the day. Three show at a time, waiting ones first;
**+N more** opens the rest. You don't have to walk over and ask.

Under the tiles, **Today** counts the steps you've completed and the parts you've
flagged for QA — failed or sent for repair — since the start of the day.

**Exercise 2.1.** Switch the station to **Machine Shop**. Say what's up next and why
it's ahead of `WO-OPS-01`, which waits under **Then**.

---

## 3. Find the unit in your hand

**You will:** go straight to the part you're holding.

Type `INJ-OPS-021` into **Scan** and press **Go**, as you would scan its traveler.
A serial opens its work order with **Start work on parts** open and that part
ticked. Close it for now: you'll assemble 021 in module 6.

---

## 4. Work a step and record as you go

**You will:** follow a step's instruction, record a measurement, and catch your own
mistake before it counts.

`WO-OPS-01` is four new injector bodies waiting at Machining.

1. Open `WO-OPS-01` from **Then** (station: Machine Shop), **Start Work**, tick
   `INJ-OPS-001`, and **Start**.
2. Read the instruction. Each field shows its target and limits: **Body OD** is
   6 mm ± 0.01.
3. Pick the gauge. **Micrometer MIC-1 (default)** is greyed out: *calibration
   overdue since &lt;date&gt;*. A gauge past its calibration can't record a
   reading. Pick **Micrometer MIC-3 (backup)**, and tell your lead MIC-1 needs
   calibrating.

**Try to break it:** type **6.02**. The field says **Out of spec**. You misread
the micrometer: correct it to **6.004**, and it says **In spec**. A reading you
correct before you complete the step never becomes a nonconformance.

4. Set **Body result** to **Pass**, then **Confirm & review**. The review lists
   everything you recorded, with the gauge. **Complete step**.

The part is recorded, but it doesn't move yet: the bodies on a work order move on
together, so 001 waits for 002 to 004. The message says so.

---

## 5. Take over a batch

**You will:** finish a batch step another operator started.

The Wash cleans a whole basket at once, so it's recorded once for the load, not per
body. Dave loaded `WO-OPS-02`'s four bodies at the end of his last shift and didn't
start the cycle.

1. Scan `WO-OPS-02`, **Start Work**, select all four, and **Start**. The parts are
   Dave's: *Assigned to someone else*, and *Currently assigned to Dave Wilson.*
2. Taking over another operator's work needs a supervisor. Casey signs in on your
   screen with their own email and password, and gives the reason.
3. The **Batch step** panel shows Dave's load, *Loading*. Under **Loading checks**,
   *Start the wash cycle*: tick **Cycle started** and **Confirm for batch**. That
   seals the load — *the load is sealed and running* — and the washer runs. You
   could leave it now; it stays in your open work.
4. When the cycle is done, under **Completion checks**, *Finish the wash cycle*:
   record the **Bath Temperature** (60 °C ± 5), tick **Cycle complete**, sign the
   **Cycle release** with your signature and password, and **Confirm for batch**.
5. **Complete load**: *Load complete: its parts move on.* All four bodies go to
   Body Inspection together. Sealing alone didn't move them — only completing the
   load does.

---

## 6. Assemble

**You will:** assemble two injectors and see what's recorded against them.

`WO-OPS-03`'s two bodies are back from the plater and waiting at Assembly.

1. Scan `INJ-OPS-021` and **Start**. Fit the nozzle, control valve and solenoid with
   new seals, record the **Assembly Torque** (25 Nm ± 2) and confirm the seals.
2. **Seal & O-ring kit**: say whether you fitted a new kit: **Used** (and how
   many) or **Not used**. The kit is an optional part, so only your answer says
   whether one came off the shelf. If you took it from a particular lot, **Name the
   lot**. Otherwise it's taken from the job's kit, else the oldest on the shelf.
3. **Complete step**. You don't scan the components: the nozzle, valve, solenoid,
   spring and seals are drawn from stock and recorded against this injector when you
   complete the step, and a seal kit too if you said Used.

   **Try to break it:** press **Complete step** before answering the kit
   question. It's refused: *"Say whether Seal & O-Ring Kit was used on
   INJ-OPS-021"*.
4. 021 waits for its lot-mate. Do the same for `INJ-OPS-022`: when it's complete,
   both move on together.

Assembly also uses a press-fit die, and a die is good for so many bodies. **PF-1**
is at its life limit, so the start uses **PF-2**, and counts the body against it.
If every die were worn out, the start would be refused until one is refurbished or
an extension is approved, and Engineering and your lead would be told.

---

## 7. When you can't run a job

**You will:** know what to do when something stops you.

Missing material, a broken fixture, a part you think is bad, or anything else that
stops the job: **go to your lead** and tell them. Don't work around it, and don't
leave a part half-done without saying so.

**Can't run this?** and **Call my lead** on your home page are dimmed previews,
not in use yet.

A machine that stops is different: report it yourself, so the schedule knows.
**Report a problem** → **Machine problem**, then what's wrong — *Machine down /
fault*, *Needs maintenance*, *Setup / changeover issue* or *Other*. The form opens
with your station's machine and the job you're running already picked, and the
reason filled in. Add a description and **Record downtime**: the machine is down
from now until it's back. Then tell your lead.

While it's down, nothing starts on that machine, for you or anyone else: *"&lt;machine&gt;
is down (&lt;reason&gt;) since &lt;date&gt; &lt;time&gt; — it can't run work until the
downtime is resolved."* Your lead and the production manager are told. Your lead
resolves the downtime when the machine is back.

Some refusals have nothing to do with you, and nobody on the floor can override
them. The refusal says who it's waiting on, and they're notified.

**A held job.** Scan `WO-TRAIN-HOLD`. The production manager put it on hold for a
quality concern, so **Start Work** is disabled and says why. Once the concern is
resolved, you can clear the hold with your lead's help, much as when you took over
Dave's load:

1. **Resume** opens *Clear the hold and resume?*, with who placed the hold and why.
2. **What resolved it** is required for a quality hold: *Quality concern reviewed
   with QA; parts re-checked*.

**Try to break it:** type your own email under **Supervisor authorization**. *"The
supervisor must be someone other than you."* Clearing a hold needs a shift lead,
production manager or QA to authorise it.

3. Casey signs in with their own email and password. **Clear hold**. The work order
   comes off hold, and its **Hold history** reads *cleared by Mike Rodriguez,
   authorised by Casey Cross*, with your note.

---

## 8. A step you're not trained for

**You will:** meet the training gate, and the supervisor who can authorise past it.

`WO-OPS-02`'s bodies are now at Body Inspection, and you're free to take them.

1. Open `WO-OPS-02`, **Start Work**, tick `INJ-OPS-011`, and **Start**. You're
   refused: *Not qualified for this step*, and under **Missing training**,
   *Dimensional Inspection Certification* — *Level 1, needs Level 2*.
2. Casey signs in on your screen and authorises it, with the reason. The record keeps
   who worked it, who authorised it, why, and what training was missing.

Body Inspection has a **first piece** check: the first body you start *is* the first
piece, and starting it calls QA. Until an inspector buys it off, no other body on the
work order can start at Body Inspection. The banner says so: *First Piece Inspection
in progress*.

**Try to break it:** go back and **Start Work** on `INJ-OPS-012`. You're refused:
*"Body Inspection is waiting on its first piece (INJ-OPS-011): QA buys it off before
INJ-OPS-012 starts."* Because you're not trained for the step either, it adds what's
waiting behind that: *Also needed once that's cleared: a supervisor (not qualified:
Dimensional Inspection Certification).* That's the point of a first piece: nothing
else is made on a setup nobody has checked.

The buy-off is the inspector's job, in the [QA Inspector](qa-inspector.md) track.
Your home page shows where it stands: once `INJ-OPS-011` is started, its first piece
shows above the tiles, *Not seen yet* until an inspector picks it up. Finish its
inspection so the inspector has readings to buy off.

**When the setup changes.** On `WO-OPS-04`, Sarah has already bought off
`INJ-OPS-031`'s first piece at Body Inspection; 032 and 033 wait there. Then the CMM
probe is replaced.

1. Open `WO-OPS-04`, **Start Work**, tick `INJ-OPS-032`, and **Start**. Casey
   authorises past the training gate, as before. 032 starts: it's covered by the
   first piece Sarah passed.
2. The green banner reads *First Piece Inspection signed off*. The probe change
   means the setup she checked is gone: press **New setup**, choose **Repair** under
   **What changed?**, write *CMM probe replaced*, and **Record new setup**. *New
   setup recorded — the next part started is a new first piece.*
3. Start `INJ-OPS-033` (with Casey again). It's the new first piece: QA is called,
   and it shows above your tiles. Sarah's pass stays on the record, marked
   superseded.

Record a new setup whenever the setup a first piece checked has changed: a tool,
an offset, a crash, a repair. Parts started before it stay covered by the old
buy-off.

---

## 9. Send a part back for rework

**You will:** take one bad part out of its lot and send it to rework, and leave a
record of why.

You've spotted a flaw in `INJ-OPS-004`'s turned diameter: a fault in the bar stock.
It shouldn't go on with the rest of the lot.

1. Open `WO-OPS-01`'s control page (**View in Control Center** on the work order).
   Tick `INJ-OPS-004` only.
2. **Rework**, choose the **Rework** step, and say why.

**Try to break it:** leave the reason empty. **Send to rework** stays disabled: a
part can't go to rework without a reason.

3. **Send to rework**. 004 is split from its lot and goes straight to Rework, so the
   rest of the lot isn't held up. Your reason is recorded as a failed inspection
   record under your name, and the part goes on an NCR with a disposition for QA
   to review. If the part already had an open NCR, your record joins it.

---

## 10. Getting a record corrected

**You will:** know what to do when you find you recorded something wrong after
completing the step.

You recorded `INJ-OPS-001`'s Body OD, then realised you measured it before the body
had cooled. The reading needs taking again.

1. **Try to break it:** on `WO-OPS-01`'s control page, open 001's history (**Show
   history**) and its **Checks**. You can see your record, but there's no way for you
   to void it. Tell QA.
2. Log in as Sarah. On the same record, **Void**, with the reason. The record stays
   on file, marked void with the reason, and Machining reopens for 001.
3. Log back in as Mike. Scan `INJ-OPS-001` and **Start**: the step opens with what
   you recorded before. Measure again, enter the new reading, and **Complete step**.

A completed record is evidence: only quality can void one, and the original stays on
file.

Two things on your home page are yours, and neither voids anything:

- **The step you just finished needs doing again.** Home shows your last one:
  *Finished … ago: &lt;step&gt; · &lt;part&gt;*. **Undo** sends the part back to that step,
  with your reason, until someone finishes the next step. Past that, or where the
  step needs approval, it reads **Undo (needs approval)**: **Send for approval** asks
  QA, and the part moves back once they approve. What you recorded stays on file
  either way; voiding it is still QA's.
- **Something's wrong with a part.** **Flag** beside it opens *Record Inspection*
  with the part, the step and you as **Detected By** already filled in.

---

## 11. When the terminal is down

There is no offline mode. If the terminal or scanner is down, record on the paper
traveler, and enter it when the terminal is back. The system records when you enter
it, not when you did the work, so say on the traveler when the work was done.

---

## 12. Your training

**Quality** > **Training** > **My Training** lists your qualifications, their levels
and when each expires; **+N more records** opens the rest. Mike's Dimensional
Inspection and Nozzle Inspection certifications are level 1, and both expire within
the month.

---

## Final task — observed

Your trainer regenerates the data, logs you in as Mike, and says only: *"Start your
shift."* Then they watch without helping:

- clock in, and acknowledge what your lead left
- take over Dave's wash load on `WO-OPS-02`, seal it, and complete it
- assemble `WO-OPS-03`'s two injectors
- machine `INJ-OPS-001`

Your trainer is watching for:

- [ ] You read the instruction and the limits before recording.
- [ ] You checked each reading against its limits before completing the step.
- [ ] You went to your lead when something stopped you, instead of working around it.
- [ ] When the system refused something, you read the refusal and acted on it.

## If your shop remanufactures

Everything above is new manufacture. A shop that also remanufactures adds these
modules; a new-build-only shop skips them. See the [shop day's reman
moments](../shop-day.md#if-your-shop-remanufactures).

### R1. Tear down a core and grade what comes out

**You will:** take a used injector apart and grade each component as it comes out.

`CORE-240220-0003` and `CORE-240220-0004` are used injectors, received and checked
in. They wait at Disassembly.

1. Scan `CORE-240220-0003` and **Start**.
2. Scan the core's identity band, and photograph the teardown layout if your bench
   has a camera.
3. **Grade each component as it comes out.** The list is what this injector should
   contain: body, nozzle and control valve. Give each a grade: **A** or **B** if it's
   serviceable, **C** if it needs reconditioning, **Scrap** if it's beyond saving.
   This injector's body and valve are good (A); the nozzle needs reconditioning (C).
   *When in doubt, grade down.*
4. A component that isn't there is **Missing**. One you didn't expect goes under
   **Found something unexpected?**

**Try to break it:** press **Confirm & review** before grading anything. You stay
on the step, and the line above the button says what's missing: every expected
component must be graded or marked missing.

5. **Complete step**. Each component is recorded with its grade, under your name.
   0003 waits for its lot-mate: tear down 0004 the same way.

### R2. Clean a core when its lot-mate is held

**You will:** clean a core in its own load, and know what to do when a held unit
keeps it from moving on.

`CORE-240210-0007` is a customer's own injector, torn down and released for rebuild.
It waits at Cleaning with `CORE-240212-0009`, which is **on hold**: its rebuild
needs work the customer hasn't agreed to yet.

1. Scan `CORE-240210-0007` and **Start**. Cleaning is done by the load: **Start a
   load** lists the units to load. 0009 is greyed out: a held unit can't be loaded.
   Tick 0007 and **Start load**.
2. Seal it: under *Start the cleaning cycle*, tick **Cycle started** and **Confirm for
   batch**. Then finish it: under *Finish the cleaning cycle*, record the **Bath
   Temperature** (60 °C ± 5), tick **Cycle complete**, sign the **Cycle release**, and
   **Confirm for batch**.
3. **Complete load**.

You're told *Load complete, but its parts didn't move: Done at Cleaning — the lot
waits for CORE-240212-0009 (on hold). Split it from the lot to let the rest move.* The
units at a step move on together, and a held unit still counts. 0007 is done; it is
waiting, not stuck.

4. **Go to your lead.** Splitting a unit from its lot is their decision, and it is
   recorded. Casey signs in, opens the work order's control page (**View in Control
   Center**), **Split…**, chooses **Selected parts**, ticks 0009, says why, and
   **Create child WO**.

0009 moves to a work order of its own and keeps its hold. The message says what
moved: *CORE-240210-0007 moved on to Nozzle Inspection*.

### R3. Inspect a core, and find a component worse

**You will:** inspect a rebuilt core's nozzle, find it needs reconditioning, and
send it down the repair it needs.

`CORE-240210-0007` is at Nozzle Inspection. Teardown graded its nozzle **A**; under
the light, after cleaning, the seat face shows light pitting.

1. Scan `CORE-240210-0007` and **Start**. You're level 1 on nozzle inspection:
   Casey authorises you, as in module 8.
2. Read **Repairs at this check**: *Nozzle Recondition* is **pre-approved** here;
   *Nozzle Replacement* **needs approval**.
3. **Visual nozzle inspection**: the result is **Needs repair**, not Pass and not
   Fail. A planned repair isn't a nonconformance. Record the gauge you used and sign
   as the one who found it.
4. **Measure spray angle**: the pitting doesn't change it. Record it and sign.
5. **Report a component found worse**: switch on **Injector Nozzle Assembly**, set
   **C — needs reconditioning** and say what you found.

When you choose **Needs repair**, you're reminded inline that it needs a finding:
record what needs repairing under **Report a component found worse** before you
complete the step.

6. **Complete step**: *awaiting QA sign-off*. The check shows *Nozzle Recondition —
   this unit goes here*: reconditioning is pre-approved, so your finding applied at
   once. Once an inspector signs the step off, the core goes to Nozzle Recondition.
   No disposition is opened.

A finding that needs approval (a nozzle beyond repair, say) doesn't apply itself: it
waits for your lead, and the core holds at the check until they decide.

## Recording your qualification

Passing the final task is the assessment. The record that lets you do the work is a
**training record**, which your QA manager writes; until it exists, the training
gate still refuses you. See [Training Records](../../workflows/quality/training-records.md).
