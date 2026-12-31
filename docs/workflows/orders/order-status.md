# Order Status

Monitor order progress and understand status indicators throughout uqmes.

## Viewing Order Status

### Tracker Page

The main **Tracker** page shows orders as cards, newest first, 25 at a time,
loading more as you scroll:

- **Order name** and the **company** it is for
- **Delivery date**, with a badge — days remaining ("6d"), **Today**, or a red
  **Overdue · 3d** once the date has passed
- **Current stage** - the stage the order is at, or "Not started"
- **Progress bar** - stages completed out of total

The card carries no part counts and no order-status badge — for those, open the
order.

!!! note "How the badge counts"
    Days are counted as calendar days, so an order due tomorrow reads **1d** all
    day today. A **completed** or **cancelled** order shows its date with no
    badge, late or not. The same badge appears on the order page, and on the
    Tracker a customer sees.

!!! note "There is no search or filter on the Tracker"
    It lists every order you can see, completed and cancelled included, in one
    scrolling column. An order with no stages yet says so on its card —
    *Work hasn't started yet.*, or *Completed.*, *Cancelled.* or *On hold.* —
    instead of drawing a progress bar. When there are no orders at all, the
    page says *No active orders to display*.

    To find a particular order, use the orders list in **Data management**,
    which searches by order number, order name, company, and customer name.

### Order Detail Page

Click an order to open it. The page carries:

- The **delivery date**, with the same badge — days remaining, **Today**, or
  **Overdue · N days**. If it has moved, *Originally &lt;date&gt;* shows the first
  date, struck through
- **Progress** through its stages, and the **Stages** list itself
- **Notes**, as a timeline
- **Order lines** — what was ordered: each line's part type, quantity and due
  date
- **Line Items** — the parts on the order, grouped by part type, with how many
  of each are done
- **Parts on this order** — each part with its type, step and status. Staff only:
  it needs `change_orders`, and customers do not see it
- **Shipping** — shipped against ordered per line (**Not shipped**, **Part
  shipped** or **Shipped**), and the shipments themselves, each marked on time or
  late. They include the customer's own units being repaired on their teardown
  work order; a unit returned and shipped again isn't a second delivery. Past its
  due date with anything still owed and undelivered, an order (and each of its
  work orders) reads Late, including units waiting at Ship and work not yet
  scheduled. A customer's own unit is owed back only if it will ship back to
  them: one scrapped or cancelled, dismantled for parts, or an exchange core
  rebuilt to stock isn't owed, and one fitted into another assembly or banked as
  a core counts as delivered. Extra units started to cover scrap are never owed;
  an order entered without lines owes its work orders' good units. A unit counts
  on the order it now belongs to, not on the work order it was built on.
  The Shipping card, the order page and on-time delivery count every shipped
  unit the same way: a customer's core counts on the repair or exchange line it
  belongs to (or on a line of its type when the order has no such line), and a
  unit beyond a line's quantity shows as over-delivery. *Ready to ship* leaves
  out units on hold, quarantined or in rework. The due date is the order's estimated completion, else its latest line's
  due date, else its work orders'; on-time delivery uses the same date
- **Details**
- **Documents** attached to the order
- **People** — the order's customer, then everyone else who can see it, each
  with how they got access (**Direct Invitation**, **Company Member** or **Staff
  Assigned**); **Invite someone** gives another person access

### When an order completes

An order completes only when its lines are delivered. A shortfall given back at
a short-close, units a cancel hands back, a job that ended with fewer good units
than planned, or a line never planned keep it open, until the work is planned
again or the short is accepted by lowering the line. An open order reads **In
progress** as soon as any of its jobs starts (a job on hold that nobody started
doesn't count), or, for a repair or exchange order, as soon as one of its
customer's cores is opened; it reads **Pending** when nothing has.
Planning new work, shipping stock against the order, voiding a shipment, and
adding, changing or removing a line all update its status; a hold or cancel set
by hand, or an RFI, is never changed by the system — and an order you set to
**Completed** by hand stays Completed: shipments, voids, line edits and jobs
ending don't change it; only new demand (a new line, or new work planned onto it)
reopens it. Importing order lines updates
each order's status the same way as adding a line on its page: a line added to a
completed order reopens it. Scrapping a finished unit after its job has closed
reopens the order too: the line is owed one again, and the remainder is planned
from the line (a closed job takes no make-up).

A repair or exchange order completes when nothing is owed and none of its cores
is still being worked or waiting to go — including an exchange order fulfilled
from stock, which has no job of its own. A mixed order isn't completed while its
repair cores are still in rebuild. A unit the customer released and that was
destroyed under the order's destroy-unreturned rule, with its destruction
recorded, counts as delivered on its line; the certificate of destruction is the
record.

No work can be planned or made for a cancelled order or an RFI, from any screen or
import — reopen it first. Moving a job to another order takes it off the old
order's line, and both orders update. Units on a job of the order with no line
don't cover a line added to the order later.

A line warns when a job on it is a different kind from the line (a new build on
a repair line, for example). That's allowed — leave it if intended.

Units planned from an order line, or made with a new work order for the order,
belong to the order from the start, so the order page, the customer's tracker
and the customer's own view all see them.

### When the delivery date moves

The first time an order's delivery date changes, uqmes keeps the earlier date as
the **original**, and it is never overwritten after that. It counts as a move
whoever made it: an edit to the order, an Orders import, the CRM sync, or a work order
whose expected completion pushed the order later. An order given its first date
has not slipped.

### Dashboard KPIs

!!! note "There are no order-delivery KPIs"
    The **Analytics** dashboard's figures are quality figures — first pass
    yield, scrap and rework rates, open issues, active and overdue CAPAs. There is no average cycle time, no "orders due this week" and
    no "orders at risk" tile.

    On-time delivery *is* measured — on **Shipping**, over the last 90 days. See
    [Shipping](../supply/shipping.md#seeing-whether-you-are-on-time).

## Progress Calculation

Order progress is counted in **stages, not parts**:

```
Progress = Completed stages / Total stages × 100%
```

The stages are the steps of the work order's process, in order. A stage counts
as complete when no active part is sitting on it and at least one part has
reached a later step.

For example:
- 11 stages on the order
- 3 complete
- Progress = 3 / 11 = 27%

## Status Indicators

### Order Status

| Status | Meaning |
|--------|---------|
| **RFI** | Request for information — not yet a firm order. Its lines count as **tentative** demand in [capacity planning](../scheduling/capacity.md#rfis-and-the-forecast), and no job can be made for it from any screen or import: *"&lt;order&gt; is still an RFI — its lines can't be planned into work until the order moves past RFI."* |
| **Pending** | Created, not started |
| **In progress** | Work underway |
| **On hold** | Temporarily paused |
| **Completed** | Finished |
| **Cancelled** | Will not be made |

### Part Status

Eighteen, in four groups.

**Moving through the work**

| Status | Meaning |
|--------|---------|
| **Pending** | Created, not yet started |
| **In Progress** | Being worked on |
| **At Outside Process** | Sent to a subcontract vendor — the part has left the building |
| **Awaiting QA** | Step done, waiting for inspection |
| **Ready for next step** | Can move on |
| **Completed** | Passed all steps |

**Held**

| Status | Meaning |
|--------|---------|
| **Quarantined** | Held for quality review |
| **Rework Needed** | Sent back for rework |
| **Rework In Progress** | Rework underway |
| **On Hold** | Parked on a decision someone else owns — a customer's authorisation, a release call after teardown |

**Finished**

| Status | Meaning |
|--------|---------|
| **Shipped** | Gone to the customer |
| **In Stock** | Completed into inventory |
| **Awaiting Pickup** | Ready for the customer to collect |
| **Scrapped** | Rejected permanently |
| **Cancelled** | Removed before production finished |

**Reman**

| Status | Meaning |
|--------|---------|
| **Core Banked** | Stored as a core |
| **RMA Closed** | Return completed |
| **Dismantled** | Torn down; its components became parts of their own |

!!! note "On Hold is not finished, and Dismantled is not output"
    **On Hold** is deliberately not a terminal status — if it were, a work
    order could close around a unit that is still waiting on someone.

    **Dismantled** *does* count as done for an order's progress, because a
    teardown order's job is to get its units taken apart. It never counts as
    something produced.

## Finding orders

The **Tracker** has no search. The orders list in **Data management** searches
by **order number**, **order name**, **company name**, and the **customer's first
or last name** — not by part serial number and not by notes. To get from a serial
number to its order, look the part up instead.

An order also opens straight from its number: `/orders/ORD-2024-0042` goes to that
order, if it is one you can see.

## Notifications

Who is told about what is decided by this organisation's **notification
rules**, not by the order itself. See [Notification
Rules](../../admin/setup/notification-rules.md).

## Exporting Status

1. Open the orders list in **Data management**
2. Search or filter it
3. Choose **Export**, then **Excel** or **CSV**

The export takes the list's current search and filters. There is no column
picker in the interface; the file carries every exported column. See [Import &
Export](../../admin/data/import-export.md).

## Customer Portal View

Customers with portal access see:

- Their orders only
- Status and progress
- Document attachments
- Simplified view (no internal data)

## Next Steps

- [Order Documents](order-documents.md) - Attach files to orders
- [Tracker Overview](../tracking/tracker-overview.md) - Detailed tracking
- [Analytics](../../analysis/dashboard.md) - Quality metrics and trends
