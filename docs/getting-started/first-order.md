# Your First Order

This tutorial walks you through creating an order, adding parts, and tracking progress through production. By the end, you'll understand the core workflow of uqmes.

## Prerequisites

Before starting, ensure you have:

- [x] Logged into uqmes
- [x] Permission to create orders (ask your admin if unsure)
- [x] At least one Part Type configured in the system
- [x] At least one Process configured for that Part Type

## Step 1: Create an Order

1. Navigate to **Admin** > **Data management** > **Orders**
2. Click **New Order**
3. Fill in the order details:

| Field | Description | Example |
|-------|-------------|---------|
| **Order Name** *(required)* | Identifier for the order | `ORD-2024-0048` |
| **Company** | The company the order belongs to | `Northern Trucking Co` |
| **Customer** | The customer contact on the order | `Tom Bradley` |
| **Estimated Completion** | When the order should be complete | `2026-03-15` |

4. Click **Create order**

!!! note "Order Name is the only required field"
    Everything else, the company included, can be left blank and filled in
    later. The order *number* (`ORD-YYYY-NNNN`) is generated for you.

Your order is created but has no parts yet.

## Step 2: Create a Work Order

An order records what the customer asked for. A **work order** is what carries
the production — and parts are created against it, so this has to come before
adding parts.

1. Navigate to **Data management** > **Work Orders**
2. Click **New Work Order**
3. Fill in:

| Field | Description | Required |
|-------|-------------|----------|
| **ERP ID** | The work order's number in the system that owns it | **Yes** |
| **Expected Completion Date** | Target completion | **Yes** |
| **Process** | The manufacturing workflow to run — only approved processes in force are offered | No |
| **Priority** | Urgent, High, Normal, or Low — Normal when left empty | No |
| **Related Order** | The order you just made | No |

4. Click **Create work order**

The work order starts **Pending** — the only status a new one can have.

!!! warning "ERP ID is required and easy to miss"
    The save fails without it. Priority lives here, not on the order — orders
    have no priority field.

!!! note "Production > Work orders is read-only"
    It is a list, with no create button. Work orders are created from the Data
    management editor above.

## Step 3: Add Parts to the Work Order

Parts are the individual items being tracked, and they are added against the
**work order** — not from the order page, which is read-only and has no
**Add Parts** control.

1. Go to **Production** > **WO control center**
2. Tick exactly one work order — the bulk bar appears at the bottom
3. Click **Add Parts**
4. Fill in:

| Field | Description | Example |
|-------|-------------|---------|
| **Part Type** | Shown, not chosen — it comes from the work order's process | `Common Rail Injector` |
| **Start Step** | Which step the parts begin at | `Teardown` |
| **Quantity** | How many to create | `8` |
| **ERP ID Start** | The number the counter starts from | `1` |

5. Confirm

Each part's ERP ID is the **work order's** ERP ID, then the **part type's own
prefix** and a counter padded to four digits — on work order `WO-0048`, a prefix
of `INJ` and a start of 1 gives `WO-0048-INJ0001` through `WO-0048-INJ0008`. You
do not type the prefix; it is set on the part type.

## Step 4: Track Parts on the Tracker

The **Tracker** page shows all orders and their progress:

1. Navigate to **Tracker**
2. Find your order card
3. You'll see:
   - The order's name and company
   - Its delivery date, with days remaining
   - The current stage, and a progress bar of stages completed

The card carries no part counts — open the order for those. The Tracker has no
search, so find the card by its name.

### Moving Parts Forward

**Parts advance automatically.** There is no "move to next step" button in the
normal flow. Advancement fires reactively whenever work at a step is recorded —
completing a substep, sealing a batch, splitting a part, or approving an
override. When the step's requirements are satisfied, the parts move on by
themselves — but only once their own work at the step is recorded (started,
completed, or a work-instruction step recorded on them). A step with no work
instructions at all is passed straight through; a batch step moves units on only
when their load completes. A lot-mate nobody started at a step waits there.

!!! tip "Lot cohesion"
    Parts that have not been split advance **as a cohort**: all parts at the
    same work order and step move together, or none of them do. A part that has
    been split from the lot advances on its own as soon as its own requirements
    clear.

See [Digital Work Instructions](../workflows/dwi/overview.md) for how a step's
substeps work.

So to move parts forward, do the work the step asks for — record the
measurements, complete the inspection, finish the substeps. The system handles
the transition.

!!! warning "Force advance doesn't skip requirements"
    The work order control page has a **force advance** control. It moves parts
    on now rather than waiting for the work to move them, but only if the step's
    requirements are met, the same as any advance. A part whose requirements
    aren't met is refused, with the reason. To get past one, complete it or
    **Request bypass** on the part (see [Moving Parts
    Forward](../workflows/tracking/moving-parts.md#requesting-a-bypass)).

## Step 5: Record Measurements (Optional)

Measurements are recorded as part of the work at a step rather than from a
standalone button on the part:

- During **Incoming Inspection**, via **Record Measurements** on the lot
- As part of an **Inspection Record**, which captures measurement results against
  each measurement definition
- Inside the operator step runtime, where a step defines measurement substeps

Measurements are logged with timestamps and user information for traceability.
See [Recording Measurements](../workflows/tracking/measurements.md).

## Step 6: Handle Issues

If a part has a problem:

1. Go to **Quality** > **Inspection records** and press **Record Inspection**
2. Pick the part, describe the issue, and set **Status** to **Fail**
3. Click **Record inspection**. The part enters quarantine and goes on an [NCR](../workflows/quality/ncrs.md),
   with a disposition opened for it

!!! note "Pending, then Fail, works the same"
    The quarantine, the NCR and the disposition happen when the record reaches
    Fail, whether it was created as Fail or saved as Pending and failed later.
    See [Quarantine](../workflows/quality/quarantine.md).

To put several parts on one NCR at once, raise it from **Quality** > **NCRs** >
**Raise NCR**. Each part on the NCR gets its own decision (Use As Is, Rework,
Scrap, etc.).

## Step 7: Complete the Order

Nothing here is a button:

1. Each part takes the status its route ends in — **Completed**, **Shipped**, **In
   Stock** or **Awaiting Pickup**, whatever the last step sets
2. When every part on a work order has ended, the work order completes itself —
   or cancels, if every one was scrapped
3. When every work order on the order has ended, and at least one completed, the
   **order** completes itself
4. The Tracker card shows every stage done

Shipping to the customer is its own step, from **Supply** > **Shipping** — see
[Shipping](../workflows/supply/shipping.md).

## What You've Learned

Congratulations! You've completed the basic workflow:

- [x] Created an order with customer information
- [x] Created a work order linking it to a process
- [x] Added parts to the work order
- [x] Tracked parts through manufacturing steps
- [x] Understood how to handle quality issues

## Next Steps

Explore more features:

- **[NCRs](../workflows/quality/ncrs.md)** - Learn NCR management
- **[Inspection Records](../workflows/quality/quality-reports.md)** - Recording inspection results
- **[Tracker Overview](../workflows/tracking/tracker-overview.md)** - Advanced tracking features
- **[Documents](../workflows/documents/library.md)** - Attach documents to orders
- **[Glossary](glossary.md)** - Reference for all terms
