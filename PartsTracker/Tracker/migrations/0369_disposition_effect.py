"""The effect record (quality hunt 1 round 6): what carrying a decision out did, on the
disposition. ended_from_status (0367, in production) is carried into it before it goes,
so no decided row loses what a correction needs.

Decided part dispositions already on file get the record the old rule implied:
- an ending with ended_from_status: ENDED from that status;
- an ending whose part is scrapped / cancelled, decided before 0367: ENDED from held
  (what a correction assumed then);
- a part at the customer: NO_EFFECT (nothing here changes what happened to it);
- a part still held at the step that raised it: none (not carried out — the decision
  still waits on a twin, as before);
- anything else: LEGACY — carried out before effects were recorded; a correction refuses
  it (raise a new disposition) rather than guess what it did.
Lot dispositions keep none: a lot's correction reads its delivery when there's no record.
"""
from django.db import migrations, models

_ENDING = ('SCRAP', 'RETURN_TO_SUPPLIER', 'RETURN_TO_CUSTOMER')
_DISCARDED = ('SCRAPPED', 'CANCELLED')
_AT_THE_CUSTOMER = ('SHIPPED', 'RMA_CLOSED')


def effect_for(d, part) -> dict | None:
    """The record a decided part disposition gets (module docstring). Pure, for the test."""
    base = {'from_step': str(part.step_id) if part.step_id else None,
            'to_step': str(part.step_id) if part.step_id else None,
            'to_status': part.part_status, 'rework_delta': 0, 'closed_order': None,
            'reopened_order': None, 'removed_from_assembly': None, 'legacy': True}
    if d.ended_from_status:
        return {**base, 'kind': 'ENDED', 'from_status': d.ended_from_status,
                'before_failure': part.status_before_quarantine or ''}
    if d.disposition_type in _ENDING and part.part_status in _DISCARDED:
        return {**base, 'kind': 'ENDED', 'from_status': 'QUARANTINED',
                'before_failure': part.status_before_quarantine or ''}
    if part.part_status in _AT_THE_CUSTOMER:
        return {**base, 'kind': 'NO_EFFECT', 'from_status': part.part_status, 'before_failure': ''}
    if part.part_status == 'QUARANTINED' and (d.step_id is None or d.step_id == part.step_id):
        return None
    return {**base, 'kind': 'LEGACY', 'from_status': '', 'before_failure': ''}


def carry_forward(apps, schema_editor):
    # `_default_manager`: historical models carry no custom manager (SecureManager isn't
    # use_in_migrations), so every tenant's rows, unscoped.
    dispositions = apps.get_model('Tracker', 'QuarantineDisposition')._default_manager
    parts = apps.get_model('Tracker', 'Parts')._default_manager
    rows = (dispositions.filter(part__isnull=False)
            .exclude(disposition_type='').exclude(disposition_type__isnull=True))
    for d in rows.iterator():
        part = parts.filter(pk=d.part_id).first()
        if part is None:
            continue
        effect = effect_for(d, part)
        if effect is not None:
            dispositions.filter(pk=d.pk).update(effect=effect)


class Migration(migrations.Migration):

    dependencies = [
        ('Tracker', '0368_pco_approved_diff'),
    ]

    operations = [
        migrations.AddField(
            model_name='quarantinedisposition',
            name='effect',
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.RunPython(carry_forward, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name='quarantinedisposition',
            name='ended_from_status',
        ),
    ]
