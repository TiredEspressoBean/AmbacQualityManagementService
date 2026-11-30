# Customer Returns

A unit the customer sends back is **new work on a unit you already know**. It is
never an un-shipment. The original shipment, its certificate of conformance and
its delivery figures stay exactly as they were. The return gets its own record,
its own work order and an NCR, and the unit is worked from there.

Reman cores that come back are different: they arrive through [core
receiving](../reman/receiving.md), not here.

## Receiving a return

On the part page of a **shipped** unit, or of one sent back unrepaired on an
earlier return, click **Receive return…**. Looking up a shipped serial opens
its part page. Each unit row on a shipment's page has **Receive return…** too,
for starting from the packing slip. The dialog
*Receive a customer return* asks:

| Field | |
|-------|--|
| **What does the customer say is wrong?** | Required. It becomes the NCR's description |
| **Customer's RMA or complaint number** | Their reference, if they gave one |
| **Process for its work order** | Required. One of the part type's approved processes: the routing the returned unit will be worked through |
| **NCR** | **Raise a new NCR** (the default), or **Put it on NCR-… — &lt;description&gt;** to add it to an open one. NCRs that already list this unit come first, marked *(already lists this unit)* |

**Receive return** then does all of this at once, and takes you to the return's
page:

- It creates a **return record**, numbered RMA-YYYY-####.
- It creates a **new part record for the same serial**, on a new work order
  with the same RMA number, through the process you chose. That work order has
  no order line, so it never counts against the customer's original order.
- It **quarantines** the returned unit under the NCR. The NCR's description
  reads *"Customer return RMA-…: &lt;what the customer says&gt;"*. The failed
  record this files is how the unit is held. It doesn't count against the
  first-pass yield of the step it lands at, because the unit failed in the
  field, not there. Its later inspections count as usual.
- It moves the unit's **life tracking** to the new record (see
  [below](#two-records-for-one-serial)).

Receiving is refused, with the reason, when:

- the unit hasn't shipped: *"&lt;part&gt; hasn't shipped (&lt;status&gt;); a
  return is of a shipped unit."*
- it's a reman core: *"&lt;part&gt; is a reman core; it comes back through core
  receiving."*
- it already came back once: *"&lt;part&gt; already came back as a return
  (RMA-…); receive this one on that unit's latest row."*
- what's wrong is blank: *"Say what the customer says is wrong."*
- no process is chosen: *"Choose a process for &lt;part type&gt;."*
- the chosen NCR is closed: *"NCR-… is closed — raise a new NCR for this
  return."*

## Two records for one serial

A returned serial has two part records, and a serial search shows both:

- **The record as it shipped.** It is left exactly as it went: still *Shipped*,
  on its work order and shipment. Its page reads *"Returned by the customer on
  RMA-…. This row stays as it shipped; the work, and its life tracking, moved to
  the returned unit."*
- **The returned unit.** All the return's work happens on this one. Its page
  reads *"A customer return — RMA-…, returned from the unit as it shipped
  (SHP-…)."*

**Life tracking moves to the returned unit.** Cycles, hours, overrides and
pending limits all move, so the limit checks see the unit's whole life. A unit
already over its limit is refused at its first start on the return's work
order, as it would have been before it shipped. The move is recorded in the
audit trail.

If the same unit comes back again later, receive it from its latest record:
the one that shipped most recently, or was sent back unrepaired. Scanning the
serial opens that latest record.

## Deciding what happens

The returned unit is quarantined, so its NCR decides it, like any
[nonconformance](ncrs.md):

| Decision | What happens | How the return ends |
|----------|--------------|---------------------|
| **Rework** or **Repair** | Worked through the return's work order, then shipped again with an ordinary shipment | **Shipped again** |
| **Use As Is** or **Not a nonconformance** | No fault to fix: shipped again, or put into stock | **Shipped again** or **Into stock** |
| **Scrap** | Scrapped | **Scrapped** |
| **Return to customer unrepaired** | Sent back as it came, with no certificate (below) | **Returned unrepaired** |

**Return to customer unrepaired** is offered only on an NCR that holds a
customer return. Anywhere else it is refused: *"Return to customer unrepaired is
a decision on a customer's returned unit only."*

Nobody sets the outcome by hand. It's recorded when the returned unit reaches
its end (shipped, scrapped, into stock, sent back unrepaired, cancelled), and
the return closes then. A unit that has finished its work but hasn't left or
gone onto the shelf keeps its return open. It waits on the Shipping page under
the return's customer, whichever process it was worked through, until it ships.
A finished unit with a decision still open on it isn't offered there, and
shipping it is refused, naming the decision.
The return follows its unit. If the unit goes back to work after reaching an
end (taken out of stock, or a shipment voided), the return reopens, and it
closes again at the unit's next end. Putting the unit on hold doesn't change
the return.

A unit shipped again goes to the return's customer automatically, unless it has
since been put on another order. Its delivery isn't counted in on-time delivery,
and the original order line is unchanged. A unit put into stock shows on the
Shipping page under the return's customer.

## Returning a unit unrepaired

Once QA has decided **Return to customer unrepaired**, the return's page reads
*"QA decided: Return to customer unrepaired, on NCR-…. Send it back with "Return
unrepaired…"."* and offers **Return unrepaired…**. Until then the button isn't
there.

The dialog *Return RMA-… unrepaired* says *"It goes back as it came, on QA's
decision: no CoC, a "returned as received" note instead, and the return ends."*
It takes **Carrier**, **Tracking number**, **Packing-slip / ERP reference** and
**Notes**, then:

- ships the unit to the return's customer on a new shipment, with **no
  certificate of conformance**;
- downloads the **Returned As Received** note to go with it;
- ends the unit as **RMA Closed**, and the return reads *Returned unrepaired*;
- closes QA's decision. If the NCR still needs its containment recorded (a
  major or critical one), the decision stays open for QA to close the usual way.
  Either way the unit can't be decided again.

It's refused for a unit on hold (*"&lt;part&gt; is on hold — release the hold
first."*), or one with any other decision still open, decided or not
(*"&lt;part&gt; has another decision still open (DISP-…); settle it first."*).

Voiding that shipment puts the unit back under its hold at its step, ready to
work, and reopens the decision and the return, so it can be sent again. The
unit's history records it: *"Shipment voided — not returned unrepaired after
all: &lt;reason&gt;"*.

A return's work order can't be cancelled while the return is open: *"RMA-… is
still open; its NCR decides the unit."*

The Returned As Received note says the unit is returned without repair and that
*no conformance to a repair standard is certified*. For each unit it gives **Our
reference** (the RMA number), the customer's reference, **Decided on**, who answered, and **Findings**: *Customer
reported: …* and *Our finding: …*, from the decision's notes. You can download
it again from the shipment's page.

## The returns list

**Quality** > **Customer Returns** lists every return: **RMA** (with the
customer's reference), **Customer**, **Unit**, **Received**, **NCR** and
**Outcome** (*Open*, *Shipped again*, *Into stock*, *Returned unrepaired*,
*Scrapped* or *Cancelled*). It shows open returns first; switch to **Closed**
or **All**. Search finds a return by its number, the customer's reference, the
serial, the customer or the NCR.

A return's page shows:

- what the customer says;
- the unit as it shipped (*"Left as it went — every delivery figure stands."*);
- the unit as it came back, its work order and its NCR;
- when it was received, and by whom.

While the return is open, *What happens next* explains QA's choices.

## Permissions

| Permission | Allows | Held by |
|------------|--------|---------|
| `view_customerreturn` | See returns | Every staff role |
| `add_customerreturn` | **Receive return…** | QA Manager, QA Inspector, Shift Lead, Production Manager, Receiving, Tenant Admin |
| `change_customerreturn` | **Return unrepaired…** | The same roles, and Shipping |
| `approve_disposition` | Decide the returned unit, including **Return to customer unrepaired** | QA Manager, Tenant Admin |

*Held by* is the groups that hold it when an organisation is created. Check
your own in [Roles & Groups](../../admin/users/roles.md).

Pricing, credit and warranty cost are not part of a return. They belong to the
system that handles money. The return records what was wrong and what was done
about it.

## Related

- [NCRs](ncrs.md)
- [Dispositions](dispositions.md)
- [Quarantine](quarantine.md)
- [Shipping](../supply/shipping.md)
