"""Backfill MaterialLot.ordered_quantity for deliveries received exact.

Receiving recorded what was ordered only when a delivery came short or over, so an exact
delivery stored none, and what a PO line still owed had to guess the order from the line's
largest recorded one (Fable final check 2026-12-08). Receiving now records it every time;
this fills in the deliveries received before.

What it does: for every received delivery (not ON_ORDER, not CANCELLED, not a piece split
off another lot) on a PO line whose ordered_quantity is null, sets ordered_quantity to its
quantity. That is the only fact left: receiving turns the expected receipt's own row into
the delivery and overwrote its quantity only when the delivery was short or over — which
did record the order — so a null on a received delivery means it came exact. Lots with no
PO line (opening stock, cores, ad-hoc lots) are left alone; they have no order.

Idempotent: only null values are filled, so running it again changes nothing. Not reversed:
a filled value can't be told apart from a receipt that recorded it.
"""
from django.db import migrations
from django.db.models import F


def backfill(apps, schema_editor):
    MaterialLot = apps.get_model("Tracker", "MaterialLot")
    (MaterialLot._base_manager
     .filter(ordered_quantity__isnull=True, parent_lot__isnull=True)
     .exclude(status__in=("ON_ORDER", "CANCELLED"))
     .exclude(erp_po_number="")
     .update(ordered_quantity=F("quantity")))


class Migration(migrations.Migration):

    dependencies = [
        ('Tracker', '0344_notificationtask_time_plant_clock'),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
