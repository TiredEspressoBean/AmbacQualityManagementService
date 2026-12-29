"""Measurement definitions named inside work-instruction content (substep body_blocks).

A measurement input carries `measurement_definition_id`; a computed value's variable
reads one by `source: "measurement_definition"` + `source_id`. They're ids inside JSON,
so no foreign key carries them to a definition's new row: a step fork (the draft's copies
of the definitions) and a definition's new version left them on the old row, and an
operator's readings were judged against the old tolerance and missed by SPC and the
required readings on the new one. Every path that moves a step's definitions to new rows
re-points the content with `remap_step_measurements`.
"""
from __future__ import annotations


def remap_measurement_refs(blocks, id_map: dict):
    """(blocks with every definition id in `id_map` replaced, whether any was)."""
    keys = {str(k): v for k, v in id_map.items()}
    changed = False

    def walk(node):
        nonlocal changed
        if isinstance(node, list):
            return [walk(n) for n in node]
        if not isinstance(node, dict):
            return node
        out = {k: walk(v) for k, v in node.items()}
        ref = out.get('measurement_definition_id')
        if ref is not None and str(ref) in keys:
            out['measurement_definition_id'] = _like(ref, keys[str(ref)])
            changed = True
        if out.get('source') == 'measurement_definition' and str(out.get('source_id')) in keys:
            out['source_id'] = _like(out['source_id'], keys[str(out['source_id'])])
            changed = True
        return out

    return walk(blocks), changed


def _like(old, new):
    """The new id in the old one's form (a string stays a string)."""
    return str(new) if isinstance(old, str) else new


def remap_step_measurements(step, id_map: dict) -> None:
    """Re-point `step`'s substep content (and its translations) from the definitions in
    `id_map` (old id -> new id) to their new rows."""
    if not id_map:
        return
    from Tracker.models.dwi import Substep, SubstepTranslation
    for sub in Substep.objects.filter(step=step):  # tenant-safe: substeps of one in-tenant step
        blocks, changed = remap_measurement_refs(sub.body_blocks, id_map)
        if changed:
            Substep.objects.filter(pk=sub.pk).update(body_blocks=blocks)  # tenant-safe: this substep
        for tr in SubstepTranslation.objects.filter(substep=sub):  # tenant-safe: one in-tenant substep
            tblocks, tchanged = remap_measurement_refs(tr.body_blocks, id_map)
            if tchanged:
                SubstepTranslation.objects.filter(pk=tr.pk).update(body_blocks=tblocks)  # tenant-safe: this row
