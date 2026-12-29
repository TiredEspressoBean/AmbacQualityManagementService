# Shipping

**Supply** > **Shipping** (`/production/shipments`)

Sending finished work and material out to customers, and keeping the record of
what went when.

## What is ready to ship

The page gathers two kinds of thing, grouped by order:

- **Units waiting at their route's Ship step** — a terminal step whose status is
  *Shipped*, so the unit has finished its work and is waiting to leave
- **Finished stock on an order**
- **A customer's returned unit** that has finished its work or been put into
  stock, listed under that customer (see [Customer
  Returns](../quality/customer-returns.md))

Finished stock that isn't on any order (spares, exchange units, build-to-stock)
isn't listed, because nobody is waiting on it. Ship it with **Ship stock…**
(below).

A customer's own material appears under that customer — see [Customer
property](overview.md#customer-property).

- **Finished reman units** — a customer's own unit at *Rebuilt — ready to return*
  or *Scope declined*, listed under that customer, and rebuilt exchange stock once
  it is on an order. The **Waiting at** column shows the unit's stage, such as
  *"Rebuilt — ready to return"* or *"Scope declined — to be returned unrepaired"*.
  See [Remanufacturing Overview](../reman/overview.md).

## Shipping something

Tick what is going and press **Ship…**.

### Scanning what's going

Each order has a box above its list: *Scan a unit or lot label to tick it*. Scan a
unit's serial barcode or the QR code on its part label, or a customer lot's label, and
it's ticked: *"INJ-… ticked."* The box clears after every scan, so you can scan the
next one straight away. A scan that can't be ticked says why, and ticks nothing:

| Scanned | Reply |
|---------|-------|
| A unit already ticked | *"INJ-… is already ticked."* |
| A unit on another order | *"INJ-… is on order ORD-… (Customer), not this one."* |
| A unit that has already gone | *"INJ-… has already shipped (SHP-…)."* |
| A unit not yet at its Ship step | *"INJ-… isn't ready to ship: it isn't at its Ship step — it's at &lt;step&gt; (&lt;status&gt;)."* |
| A work order's barcode | *"“WO-…” is a work order — scan the unit's label."* |
| Anything else | *"No unit matches “…”."* |

The dialog takes:

| Field | |
|-------|---|
| **Carrier** | *"UPS Ground, customer pickup…"* |
| **Tracking number** | Can be added later |
| **ERP shipper / packing-slip number** | Your reference in the system that owns the paperwork |
| **Expected delivery** | |
| **Notes** | |

Shipping **prints the packing list**. If the customer has **CoC with every
shipment** set on their company record, the certificate prints with it — the
page shows a badge on those customers so you know before you ship.

### Shipping your own stock

**Ship stock…** sends what's on your shelf to a customer you name in the
dialog:

- **Units**: finished serial units in stock (spares, exchange units,
  build-to-stock). *Scan or type a serial*, then **Add unit**. Only a unit in
  stock or awaiting pickup is accepted: *"&lt;part&gt; isn't in stock — only
  finished stock ships from here."* A unit on hold, or with a decision still
  open, is refused as anywhere else.
- **Lots**: material, such as surplus bar stock or a kit. Scan or type the lot
  number. Shipping **part** of a lot splits the remainder off and ships only
  what is going.

A shipped lot takes the status **Shipped**. A certificate of conformance goes
with the shipment on the same rule as any other: the customer's **CoC with every
shipment** setting.

UQMES records which units and lots went to whom. The sale itself, its price
and invoice, belongs to the system that handles money.

## After it has gone

The shipment page keeps the paperwork **editable after shipping** — a tracking
number that arrives later goes on the existing record rather than needing a new
one.

**Void…** reverses a shipment, with a **required reason**, and puts the units and
lots back where they were. It's for Shipping, Production Manager, QA Manager and
Tenant Admin (`void_customershipment`): a void rewrites shipping history and the
on-time figures. A reman unit goes back to the stage it left from
(*Rebuilt*, *Scope declined* or *Rebuilt to stock*) and can ship again.

A lot that was **split** to ship part of it rejoins the lot it came from: one lot
number again, with the rejoin and your reason on both lots' history. So a wrong
quantity is fixed by voiding and shipping the right amount, not by correcting
stock by hand afterwards. If the lot it came from has since been rejected,
scrapped or shipped, the piece stays a lot of its own.

A shipment one of whose units the customer has since returned can't be voided:
*"&lt;part&gt; came back as a return (RMA-…); the shipment it left on stands."*
The return is the record of it coming back.

The wrong carrier or tracking number isn't a void: correct it on the shipment's
paperwork, which stays editable.

!!! tip "Void rather than ship a correction"
    Voiding restores the record to what it was. Shipping a second time to fix a
    mistake leaves two shipments and an on-time figure that reflects neither.

## Returning a customer's own material

The board has a second half, grouped under the customer it belongs to:
**Customer property** — their material sitting in your stores, which can go back
to them. It is filtered on the lot having an **owner**, independently of any
Ship step, so it appears whether or not anything is on a route.

The ship dialog is lot-aware: *"Blank quantity ships the whole lot; less splits
that much off and the rest stays"* — so a partial return works.

!!! note "Customer property is identified and protected throughout (ISO 9001 §8.5.3)"
    Consumption draws it only for that customer's work, requirements never cover
    anyone else's demand with it, dock metrics leave it out of the rejected-PPM
    figure, and the lot label prints the owner *"so nobody draws it into someone else's job"*.

## Seeing whether you are on time

- **Shipping** shows **on-time %** over the plant's last 90 days. A customer's
  repaired unit counts against its order line, or the order's due date
- An order's **Shipping card** shows shipped against ordered per line, the
  shipments themselves, and flags lines that are late

### What it measures against

Each shipment is scored against the work order's **order line due date** where
there is one, and the work order's own **expected completion** where there
isn't — so a shop that raises work orders directly is still measured.

!!! important "Read the percentage and the unmeasured count together"
    A work order carrying **neither** date cannot be judged on time. It is
    excluded from the percentage and **counted beside it**, as *"N not
    measurable"*.

    *100% (2 of 2) · 4 not measurable* is a very different claim from *100%*. If
    the unmeasured count is high, the percentage is describing a small corner of
    your shipping, and the fix is to get due dates onto the work that lacks
    them.

    A dash means nothing in the window could be scored at all.

!!! note "This is OTD to the CUSTOMER"
    Supplier on-time delivery is a different measure, on the receiving side —
    see [Receiving Metrics](overview.md#receiving-metrics).

## Next Steps

- [Supply Overview](overview.md) — receiving, the other direction
- [Locations & Cycle Counts](locations.md) — where stock sits in between
