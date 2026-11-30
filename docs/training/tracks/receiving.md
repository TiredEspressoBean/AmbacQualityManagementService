# Receiving

Receiving's slice of [the shop day](../shop-day.md): taking in what arrives, checking
it, clearing what holds it, sending back what's wrong, and putting away stock you can
find again. Every exercise is on the training shop, and every record it names is one
the training seed creates.

**About 2½ hours**, in one sitting. **Before you start:** nothing. The
[Purchasing](purchasing.md) track is the other half of the supplier relationship.

!!! warning "On a training instance only"
    Every exercise writes real records: a lot you accept becomes stock that
    production draws from. See the [training program](../index.md).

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
| **Luis Ortega**, Receiving, `luis.recv@demo.ambac.com` | Every module |

Every password is `demo123`.

---

## 1. Your desk

**You will:** read the receiving home page.

Log in as Luis. **Receiving dock** links what you do every day: **Receive a
delivery**, **Incoming**, **Receiving inspection**, **Material lots** and **Cycle
counts**.

**Late deliveries** lists what's overdue or due soon. Each row names the supplier and
whom to chase there (*Great Lakes Diesel (Dana Fischer)*), the PO and line, and what
was said the last time somebody chased it. Chasing is [Purchasing's](purchasing.md);
the card tells you what's coming and when.

**Supply** > **Materials** is the same picture by status: **On order**, **Late**,
**Awaiting inspection**, **On hand**, **Held**, **Rejected**.

---

## 2. Receive a delivery

**You will:** book in a short delivery against what was expected.

1. **Materials** > **On order**. `RCV-EXP-0102` is 150 Common Rail Injectors on
   `PO-2026-EXP0102`, overdue.
2. **Receive** on its row. Enter the supplier's lot number (`GLD-24-8812`), a
   quantity of **120**, and a heat number (`H-55021`).
3. A short delivery asks a question: *30 fewer than the 150 on order. What does the
   packing slip say?* Choose **More coming**: the other 30 stay on order with the
   same supplier, PO and promised date. **That's all** stops planning on them;
   closing the PO line is done in the ERP.
4. **Receive lot**: *Lot LOT-2026-00001 received — waiting on incoming inspection.*

**On order** now shows the 30 still owed, still overdue.

**Chose That's all, but the slip says more is coming?** The lot's **Ordered** line
reads *nothing more expected*. **Reopen the rest** puts what's still owed back on
order, with the same PO, line and promised date, and keeps your reason on the lot.

!!! important "The system never guesses a short delivery"
    Guessing either strands a balance forever or closes a line that's still owed.
    The packing slip tells you which; you say it.

A heat number is required where the material needs one: without it the lot is held
until it's entered (module 4). Photograph the CoC and packing slip into the dialog at
the dock, while they're in your hand.

**Keyed the quantity wrong?** `RCV-MAT-0005` was booked in as 120; the packing slip
says 12. On its row's menu, **Correct receipt…**, enter what actually arrived and
why. The receipt itself changes, and what's on hand with it, so the sheet for the
ERP (module 8) carries 12. It's offered only while nothing has been taken from the
lot. **Adjust quantity…** is something else: stock that's gone missing since it
arrived, where the receipt was right.

Booked it against the wrong supplier, PO or line? On the lot, under **Came from**,
**Correct receipt details** and say why. Like the quantity, this is only offered
while nothing has been used from the lot, split off it or adjusted.

---

## 3. Inspect it

**You will:** run an incoming inspection and accept the lot.

1. **Awaiting inspection** > `LOT-2026-00001` > **Inspect**. The sample plan says
   what to check: *Inspect 20 of 120 · Accept ≤ 0 · Reject ≥ 1*.
2. **Run Inspection (DWI)**. Record the Outer Diameter (`25.01`, in spec), set
   **Pass**, and **Sign as detected by**.
3. **Confirm & review**. The review asks for defects found in the sample of 20 and
   says what that means: *Total defective: 0 … will ACCEPT*.
4. **Accept lot**.

A defect you record counts even when every reading is in spec: pitting on a
sampled bar makes it *Total defective: 1 (a recorded defect: Corrosion pitting)*,
and under this plan the lot is rejected.

**Incoming Inspection** (in **Supply**) is the same queue with parts back from a
subcontract vendor mixed in; **Inspect** opens the same runtime for both.

---

## 4. Holds

**You will:** clear the hold you can, and recognise the one you can't.

`RCV-MAT-HOLD` (Bargain Bolts LLC) is *Held for 2 reasons — each clears on its own*:

| Hold | Who clears it |
|------|---------------|
| *Awaiting heat number* | You: enter it from the mill certificate. |
| *Unqualified supplier* | *A quality manager can release this hold.* |

1. **Review hold**. Enter heat number `BB-7731` and **Save**: *Heat number saved —
   the hold has cleared.*
2. The lot is still held. That's normal: it moves on when the **last** hold goes.
   There's no release button for the supplier hold, because it's a judgement, not
   missing paperwork.

`RCV-MAT-0007` reads *Whole-lot reject requested*: an inspector asked to reject the
whole delivery and the QA manager decides. Rejecting a whole lot isn't yours either.

---

## 5. Send it back

**You will:** return a rejected lot and tell planning a replacement is coming.

1. **Rejected** > `RCV-MAT-0006` > **Ship back**. *Returning to Great Lakes Diesel.
   Send the RTV sheet with the goods. Any credit is settled in your ERP.*
2. Enter the supplier's RMA (`RMA-GLD-4471`) and the carrier and tracking.
   **Print RTV sheet** to go in the box.
3. Tick **The supplier is sending replacements** and give the promised date.
4. **Mark shipped back**.

**On order** now lists 80 replacements on `PO-2026-0006` for that date. That line is
the only thing that tells the planner the shortage has an end.

### A customer sends one back

**You will:** receive a unit a customer returned.

Midwest Fleet Services has sent back `INJ-ESC-002`, one of the two injectors that
shipped from the wash load QA is now investigating. Their RMA number is
`MFS-RMA-2297`, and their note says *"Sticking open; carbon on the nozzle."*

1. Type `INJ-ESC-002` into the lookup on your home page (*Look up a work order,
   serial, lot or location…*). A unit that has shipped opens on its own page: it
   reads *Shipped*, and its **Shipment** is `SHP-2026-000003`. Click **Receive
   return…**. (Starting from the packing slip works too: open `SHP-2026-000003`,
   and each unit row has its own **Receive return…**.)
2. *Receive a customer return*: put their note in **What does the customer say is
   wrong?**, their RMA number in **Customer's RMA or complaint number**, and pick
   **Injector Reman** as the **Process for its work order**.
3. Under **NCR**, choose the one marked *(already lists this unit)*, whose
   description starts *Wash Bath Thermometer TH-1 found reading 8 °C low*. That's
   the finding this unit belongs to.
4. **Receive return**. You land on the new return, `RMA-…`: the unit as it shipped,
   the unit as it came back (*Quarantined*), its work order and the NCR.

Open the part again. The shipped record reads *"Returned by the customer on RMA-….
This row stays as it shipped; the work, and its life tracking, moved to the
returned unit."* Nothing about the original shipment changed. QA decides what
happens to the unit next.

**Try to break it:**

- look for **Receive return…** on `INJ-ESC-002`'s shipped record again. It's
  gone: that shipment's unit has already come back. If it comes back again later,
  it's received from its latest record.
- open `INJ-ESC-003`. It never shipped, so there's no **Receive return…** at all.

See [Customer Returns](../../workflows/quality/customer-returns.md).

---

## 6. Put it away, and count it

**You will:** move a lot into stores and run a blind count.

**Supply** > **Locations** shows the shop's storage: **Main Stores** holds racks
**A** to **D**, each with three shelves (`A-1` … `D-3`), and **Finished Goods** holds
racks **F1** and **F2**. Each rack and building counts what its shelves hold.

1. Open **Main Stores** > **Rack A** > **A-3**, an empty shelf. Scan or type
   `LOT-2026-00001` into *Scan a lot or unit to put it in A-3…* and **Put here**:
   *Lot LOT-2026-00001 → A-3*. Each location keeps who moved what in and out.
2. Open shelf **A-1**, turn on **Blind** and **Count this location**. A count covers
   exactly the location you start it on, so count the shelf the stock sits on. The
   count sheet lists the lots without their quantities.
3. Count each one: everything as expected except **Seal & O-Ring Kit**, where you
   find **396**. **Submit count**.
4. **Differences**: `STOCK-CRI-SEAL` 400 expected, 396 counted, −4, *Short*. *A lead
   applies the count to UQMES.* **For the ERP** is the same difference to key into
   the ERP.

Count blind when you want an honest number: a counter who can see the figure tends to
find it.

**What's due.** **Supply** > **Cycle Counts** opens on **Due**: how often something is
counted follows its class. **Solenoid Coil** is class **A**, counted every 30 days, and
is overdue. **Injector Spring** is **B**, every 90 days, and overdue too. **Common Rail
Injector** is **C** and has never been counted. **Control Valve Assembly** is also A, but
it was counted recently, so it isn't listed. **Count accuracy, last 90 days** above the
tabs gives each class's share of counted lines within tolerance, and **12-month trend**
charts it month by month.

---

## 7. Stage the bench

**You will:** put out what the next jobs need.

**Scheduling** > **Staging List** reads the solved schedule and lists, per station,
what each job consumes, from which lot and where it is.

1. If `WO-TRAIN-BOTTLE` isn't listed, widen it to **next 24h**: the staging list only
   shows work scheduled inside its window, and a job just outside it isn't missing.
2. **Assembly Cell** > `WO-TRAIN-BOTTLE` · Assembly: five lines, from the
   `STOCK-CRI-*` lots, each with the shelf it's on (`A-1`, `A-2`, `B-1`, `B-3`). **Confirm** the Control Valve Assembly line: it
   reads *took 2*.
3. When you picked a different lot from the one suggested, **Took another** records
   the lot you actually took. That keeps the trace honest.

*The schedule is stale — these times may have moved* means re-solve before staging.
That isn't yours: tell the planner.

---

## 8. Hand the receipts to the ERP

**You will:** produce the sheet the ERP is keyed from, and mark it done.

The ERP holds the purchase orders, so it needs to know what arrived. **Materials** >
**Receipts for ERP**: *One row per delivery, by PO line: what was received,
accepted, rejected or is still awaiting a decision. Key it into the ERP, then mark it
posted here.*

1. **Download** the sheet and key it into the ERP.
2. **Mark N as posted**: *deliveries marked as posted to the ERP.* The next sheet
   holds only what's new.

Deliveries still *awaiting a decision* are on the sheet marked *Awaiting decision*,
and can't be marked posted until inspection decides them.

**Marked one posted that you hadn't keyed?** Open the lot: *Posted to ERP* shows the
date with **Unmark**. Say why, and the delivery goes back on the next sheet. The mark
it had and your reason stay on the lot.

---

## R. Cores (reman shops)

!!! info "Skip this section if your shop doesn't reman"

### R1. A core arrives with its identity

1. **Remanufacturing** > **Dashboard** > **Receive Core**. Serial `CRI-77821-MF`, type Common
   Rail Injector, **Customer Return** from **Midwest Fleet Services**, **This unit
   goes back to them**, for order `ORD-2024-0044`. Note what you see in **Condition
   Notes**. **Receive Core**.
2. The core is *Received · Returns to customer*. **Start teardown** opens its first
   step, the check-in: scan the identity band, photograph it as it arrived, set the
   arrival condition, and sign. *Cores arrive as-is from the field - record what you
   see, don't clean yet.*
3. **Complete step**: *Step submitted — awaiting QA sign-off.* It goes on to
   Disassembly when QA signs.

**Picked the wrong fulfilment or order?** While the core is still *Received*, before
teardown starts, **Correct receipt…** on its page changes the mode or the order, with
a reason. Repair and return needs the order it came in for. Once teardown starts, the
receipt stands.

### R2. A pallet arrives without serials

1. **Core Lots** > **Receive in bulk**: Common Rail Injector, **40** units. *Received
   CORELOT-2026-0001: 40 × Common Rail Injector*, 40 / 40 unidentified.
2. **Identify a unit**: grade it, give the serial it carries, **Identify and next**.
   Each one gets the next core number (*CORE-2026-0002 identified from
   CORELOT-2026-0001*) and the count drops: 39, then 38.

A unit with no identity on arrival can't be somebody's own unit coming back, so it is
an exchange core by definition.

---

## What isn't yours

| Not yours | Whose |
|-----------|-------|
| Release a supplier or approval hold | QA manager |
| Reject a whole lot | QA manager |
| Apply a cycle count | A lead |
| Chase the supplier, change a lead time | Purchasing |
| Re-solve a stale schedule | Planner |

---

## Final task — observed

Your trainer regenerates the data, logs you in as Luis, and says only: *"The truck
brought `PO-2026-EXP0101`: 180 of the 200, and the slip says that's the lot. Get it
into stores, and send back what we rejected last week."* Then they watch without
helping:

- receive the 180 and record that nothing more is coming on that line
- inspect and accept it, then put it away in Main Stores
- ship back `RCV-MAT-0006` with an RMA, saying whether replacements are coming
- name who clears `RCV-MAT-HOLD`'s supplier hold

Your trainer is watching for:

- [ ] You read the packing slip before answering the short-delivery question.
- [ ] The lot went into stores only after it was accepted.
- [ ] You said who decides the holds that aren't yours.

## Recording your qualification

Passing the final task is the assessment. The record is a **training record**, which
your QA manager writes. See [Training Records](../../workflows/quality/training-records.md).
