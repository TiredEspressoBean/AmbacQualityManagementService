# Scheduling

The **Scheduling** section plans when work happens: which job runs on which
resource, in what order, and whether the plant can absorb what's been promised.

!!! info "Where to find it"
    **Scheduling** in the sidebar. It's collapsed by default — click the section
    header to expand it.

## The surfaces

| Page | Answers |
|------|---------|
| **[Schedule (Gantt)](gantt.md)** | What runs where, and in what order |
| **Calendar** | When the plant is *not* working |
| **[Capacity Planning](capacity.md)** | Can we absorb the coming months of demand — firm orders, RFIs and the forecast? |
| **[Volume Forecast](forecast.md)** | What new builds we expect, by part type and month |
| **Staging List** | What to put at each bench before the operator arrives |
| **Operator Hours** | Attendance, and the job time on operators' step records |
| **Requirements** | What to buy, build, and procure to hit the schedule |

The Gantt is the board everything else supports. The calendar feeds it working
time, capacity is the coarse long-range layer above it, and staging, hours, and
requirements are its reports.

## Calendar

**Plant closures, who's out, and overtime — the working time the scheduler plans
against.**

Click one or more days, then add:

- **Add closure** — a plant shutdown
- **Add absence / meeting** — someone unavailable
- **Add overtime** — extra working time
- **Add recurring…** — a repeating pattern

Filter by **Company** / **My crew** / **Me**, and by shift or work center.

Closures and absences are time the scheduler will **not** plan into; overtime
works the other way, adding working time it **will** plan into. Either way the
calendar is what the solver treats as available hours, and keeping it current is
what makes the Gantt's dates believable.

An entry made wrong (the wrong day, the wrong crew) is removed and added again.
Each entry in the day's list has its own **Remove**, named for what it removes,
and it asks you to confirm. Then **re-solve**, since the plan was made against the
calendar as it stood.

## Staging List

**What to put at each bench before the operator gets there — the next window of
scheduled work.**

View **By station** or **By material**, filter to a single station, choose the
window — **4h / 8h / 12h / 24h**, defaulting to 8 — and print the round's two
sheets: the **Pick Sheet** (one walk of the shelves, by location) and the **Kit
Sheet** (what goes to each bench). See [Picking material for
jobs](../supply/overview.md#picking-material-for-jobs).

Each station shows its jobs with a staged count (*2 jobs · 0/2 staged*), and
each job lists its materials with quantity, **source lot** and **location** —
*Injector Spring ×4 · &lt;lot&gt; · A-2*. Optional lines are marked
**(optional)**. A step that consumes nothing says so rather than showing an
empty table.

### Recording what was picked

| Action | Does |
|--------|------|
| **Confirm** | Marks that line staged; the station count moves, and it records who staged it |
| **Took another** | You picked a different lot than the one suggested — records the lot actually taken |
| **Mark staged** | The whole job at once. Needs the staging permission (shift leads, planners, receiving), not work-centre editing |

!!! tip "\"Took another\" is not an error path"
    The picker grabs what is physically nearest. Recording the real lot is what
    keeps traceability honest — the suggestion was only a suggestion.

!!! warning "An empty list is usually the window, not a fault"
    The page defaults to **8 hours**. On a plant holiday, a shutdown, or a quiet
    shift that is legitimately empty, and it says so: *"Nothing scheduled in this
    window. Try a longer window, or check the schedule board."*

    **Widen the window before concluding anything is broken.** This doubles as
    the quickest way to confirm a calendar exception reached the solver — add a
    holiday, and that day's 8-hour view empties while a 24-hour one does not.

!!! warning "Watch for the staleness banner"
    The staging list is derived from the last solve. If the schedule has moved
    since, the page warns that the times may have changed and prompts a re-solve.
    A stale staging list sends material to the wrong bench.

## Operator Hours

**Shop hours per operator — on-shift attendance, and the time on their step
records.** Covers shop-floor operators only (Operator and Shift Lead).

For a date range, per operator:

| Column | Is |
|--------|----|
| **On-shift hrs** | Time clocked in, less breaks and lunch |
| **Direct hrs** | Time working at steps, counted only while on shift |
| **Rework hrs** | The part of direct time spent on rework — included in direct, not added to it |
| **Unallocated hrs** | On-shift minus direct: at work, but not at a step |

Four cards above the table give the totals. The page, its **CSV** and its **PDF**
all use the same figures.

### Where direct time comes from

Nobody clocks onto a job. Direct time is worked out from the step records an
operator already makes by starting and completing work:

- A step's time runs from when the operator started it until the part left the
  step — or until now, while it is still running. It is credited to the operator
  who claimed it, or to whoever completed it.
- A step left running stops counting at that operator's **first clock-out**
  after it started, so a run left open overnight doesn't count against the next
  shift. Going on break or lunch is a pause, not a clock-out.
- It counts only while that operator was **on shift**: no clock-in, no direct
  time; breaks and lunch are excluded.
- Work running at the same time is **shared, not added**. A lot at one step is
  one stretch of time, not one per part; two jobs at once split the time in
  proportion to their parts.
- Time while the work order was **on hold**, or the part was **out for outside
  processing**, is left out.
- **Rework** is a repeat visit to a step, or a rework step.
- Setup and run time are not separated here. Step Timings separates them per
  step, across runs — see [Measured times](setup.md#measured-times).

### By work order

Below the table, **By work order** splits the same direct time by work order
and operator, with rework — *for costing in the system that prices it*. Its
**CSV** and **Excel** exports need `export_data`, and each export is recorded.
The same figures for one job are on the work order's **Labor** tab — see
[Work Order Basics](../work-orders/basics.md).

### Approving time

The **Awaiting approval** card lists finished attendance entries — shift,
break and lunch — in the page's date range that nobody has approved yet, with
operator, type, start and hours. **Approve** one at a time, or **Approve all
(N)**. Job time is not approved line by line: it follows from the step records
and from the attendance it is clipped to, so correcting a clock time corrects
the direct hours too.

You can't approve your own time: your entries read *Your time*, with no button.
An entry still running can't be approved until it ends. Approving needs
`approve_timeentry`, held by default by **Shift Lead**, **Production Manager**
and **Tenant Admin**. Without it the card isn't shown.

**Correct times** on an entry fixes a clock-in or clock-out that was wrong, before
it is approved: change the time, give a **reason**, and the hours recalculate. Each
change and its reason are kept on the entry. Correct first, approve second: an
approved entry leaves this card, and can't be corrected here.

Everyone else's time entries are a lead's to change. Editing someone else's
entry, even just its notes, needs `approve_timeentry`; without it you get
*You can edit only your own time entry.*

## Requirements

**What open demand needs — material to buy, components to build, tooling to
procure — and what customers are owed, by when. Rows past their order-by or due
date are flagged.**

Five sections, one under another on the page:

| Section | Covers |
|---------|--------|
| **Source (buy)** | Purchased material short of coverage: what open work still has to draw (less what's already been drawn into it), against stock and expected deliveries. See [Turning a shortage into an expected delivery](#turning-a-shortage-into-an-expected-delivery) |
| **Recover (tear down)** | Teardown proposed to refill recovered stock — see [Planning a teardown](#planning-a-teardown) |
| **Produce (build)** | In-house component work orders pegged to open demand |
| **Tooling** | Fixtures, tools, dies and NC programs not yet on hand |
| **Ship** | Open order lines still to ship, by due date — see [What ships when](#what-ships-when) |

### What ships when

The **Ship** section lists open order lines still to ship, grouped **Overdue**
first (in red), then by due month, then **No due date**. It is read-only — a
**Shipping** link beside its count goes to where shipping is done. Shipping's
Home has a **What ships when** tile that opens this page.

| Column | Shows |
|--------|-------|
| **Due** | The line's due date, red when past |
| **Order** | The order and line number, with the customer underneath; an RFI line carries *RFI · tentative*, and a remanufacture line its [fulfilment](../orders/creating-orders.md#order-lines) — *Repair & return* or *Exchange* |
| **Part type** | Its name and ERP id |
| **To ship** | Units still to ship — *of &lt;quantity&gt;* when some have gone |
| **Planned / not yet** | Of those, how many are on work orders and how many aren't yet planned (amber when any) |
| **Status** | *&lt;N&gt; ready to ship*, *in work* or *not started* |

Shipped means parts on the line's work orders that have shipped — the same rule
as the order page — so a fully shipped line drops out. A **repair-and-return**
unit counts for its line too: a core received for that order, of the line's part
type, and worked on its own teardown work order is planned, ready or shipped on
the line like any other unit — one awaiting pickup reads *1 ready to ship*. Only
open lines on orders that aren't completed or cancelled are listed; a deleted
line drops out. RFI lines are shown muted: a deal
not yet won. There are no forecast rows: a forecast isn't a customer's order.

The CSV and PDF carry the same rows (in the CSV, **Lane** = *Ship*).

### Turning a shortage into an expected delivery

Each **Source (buy)** row has a checkbox, with select-all in the header, and the
material cell shows its **part number** and **preferred supplier** under the
name. Tick rows and **Add expected deliveries (N)** opens *Add expected
deliveries*.

You can give one **PO number** for the whole set (optional), then per row a **quantity**
(pre-filled with the shortage), a **promised date** (pre-filled one lead time
from today), a **supplier** (pre-filled with the preferred one) and a **PO
line**. It records every row or none.

A delivery covers the shortage only if it's promised by the row's **need-by**
date. One promised later is still recorded, and **Incoming** shows its date with
**after need**, but the row stays: the work is still short on the day it needs the
material. That row is the one to expedite, either by asking the supplier for an
earlier date or by telling the planner the work will wait for it.

!!! important "Nothing is purchased here"
    This closes the loop between *what we are short of* and *what we are
    expecting*, so planning stops flagging a gap someone has already dealt with.
    The buying itself happens in the system that owns it — you are recording the
    answer, not making it.

    Which is why it offers a PO number: you are telling UQMES an order already
    exists. See [Loading what is on
    order](../supply/overview.md#loading-what-is-on-order).

### Planning a teardown

**Recover** is the bridge between the core bank and buying. Rather than
purchasing a component, it asks whether tearing down cores you already hold
would cover the need — each row naming the core type, how many are **in bank**
and already committed, what the teardown would **cover** (*"2.3 of 5 needed · 1
on shelf · 1.7 on the way"*), and a start-by date.

**Plan teardown** commits those cores to a future teardown work order. Nothing
on the page commits a core on its own.

!!! note "This is for exchange rebuilds"
    Recovered stock refills the pool that exchange units are rebuilt from. A
    repair-and-return unit is rebuilt with its own components, so it never draws
    on this. See [Rebuild](../reman/rebuild.md#two-kinds-of-replace).

Note this is the **plan-ahead** path. Tearing a core down now starts from the
core itself — see [Teardown](../reman/disassembly.md).

Order-by dates come from the live schedule, so they move when the schedule
moves. Rows past their order-by date are flagged.

Exports to **CSV** and **PDF**.

## Next Steps

- **[Schedule (Gantt)](gantt.md)** - The planning board
- **[Capacity Planning](capacity.md)** - The long view
