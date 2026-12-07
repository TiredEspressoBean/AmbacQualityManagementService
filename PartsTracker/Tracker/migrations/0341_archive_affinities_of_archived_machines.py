"""Close the step eligibility of machines already deleted (archived) before
services.mes.equipment.archive_equipment did it at the source. Each affinity gets the
same marker the service writes, so a restore can tell these from ones a person archived.
Idempotent: only open affinities of archived machines are touched."""
from django.db import migrations
from django.utils import timezone

MARKER = "Machine archived: {id}"


def archive_affinities(apps, schema_editor):
    StepEquipmentAffinity = apps.get_model("Tracker", "StepEquipmentAffinity")
    ArchiveReason = apps.get_model("Tracker", "ArchiveReason")
    ContentType = apps.get_model("contenttypes", "ContentType")
    ct, _ = ContentType.objects.get_or_create(app_label="Tracker", model="stepequipmentaffinity")
    now = timezone.now()
    for a in (StepEquipmentAffinity._base_manager
              .filter(archived=False, equipment__archived=True)
              .only("id", "equipment_id", "tenant_id")):
        StepEquipmentAffinity._base_manager.filter(pk=a.pk).update(archived=True, deleted_at=now)
        ArchiveReason._base_manager.update_or_create(
            content_type=ct, object_id=str(a.pk),
            defaults={"reason": "obsolete", "tenant_id": a.tenant_id,
                      "notes": MARKER.format(id=a.equipment_id)})


class Migration(migrations.Migration):

    dependencies = [
        ("Tracker", "0340_scheduleresult_activated_at_and_more"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]

    operations = [
        migrations.RunPython(archive_affinities, migrations.RunPython.noop),
    ]
