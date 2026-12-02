"""The optional part "used?" exhibit (user ruling 2026-11-24; services/mes/optional_usage).

- Injector Build's Assembly asks, per unit, whether the Seal & O-Ring Kit (an optional
  BOM line, 25% usage for planning) went in: a substep of its own, required of every
  unit. `WO-OPS-05`'s INJ-OPS-041 waits there unstarted for the Operator track, and
  Complete is refused until it's answered.
- "Injector Build - Authoring Draft (SHOWCASE)": a DRAFT copy whose Assembly (forked
  for the draft) carries an optional substep, so the authoring refusal can be shown —
  a "used?" question can't go on an optional substep.

Runs LAST in the scenario: the question is required, so every walk above that
completes Assembly would otherwise have to answer it. Units still at Assembly when the
seed ends answer it as the floor would.
"""
from __future__ import annotations

from ..base import BaseSeeder
from .dwi import _doc, _nid, _para
from .routes import BUILD, process_named

SUBSTEP_TITLE = "Seal & O-Ring Kit"   # the part's own name, as the operator sees it on the BOM
DRAFT_SUFFIX = " - Authoring Draft (SHOWCASE)"
OPTIONAL_TITLE = "Dress the nozzle seat (if marked)"


class DemoOptionalPartSeeder(BaseSeeder):
    def __init__(self, stdout, style, tenant, scale="small"):
        super().__init__(stdout, style, scale=scale)
        self.tenant = tenant

    def seed(self, users):
        from Tracker.models import BOMLine, Substep
        from Tracker.services.mes.optional_usage import substep_refusal
        from .routes import route_steps

        process = process_named(self.tenant, BUILD)
        if process is None:
            self.log("  Injector Build not found; skipping the used? exhibit", warning=True)
            return {}
        assembly = route_steps(process).get("Assembly")
        line = (BOMLine.objects.filter(tenant=self.tenant, consumed_at_step=assembly,
                                       is_optional=True, material__name="Seal & O-Ring Kit",
                                       archived=False).first() if assembly else None)
        if line is None:
            self.log("  No optional Seal & O-Ring Kit line at Assembly; skipping", warning=True)
            return {}

        body = _doc(
            _para("Fit a new Seal & O-Ring Kit only if the old seals are cracked, flattened "
                  "or cut. Say whether you did, for this injector."),
            {"type": "optionalPartUsed", "attrs": {
                "node_id": _nid("Assembly", "seal-kit-used"), "label": "Seal & O-Ring Kit used?",
                "required": True, "bom_line_id": str(line.id)}},
        )
        refusal = substep_refusal(body)
        assert refusal is None, refusal
        # Matched without case: a re-seed over the earlier "Seal & O-ring kit" renames it
        # rather than adding a second one.
        fields = {"title": SUBSTEP_TITLE, "body_blocks": body, "is_optional": False,
                  "scope": "sampled", "sampling_rule": None, "once_per_lot": False}
        substep = Substep.objects.filter(tenant=self.tenant, step=assembly,
                                         title__iexact=SUBSTEP_TITLE).first()
        if substep is None:
            substep = Substep.objects.create(
                tenant=self.tenant, step=assembly,
                order=Substep.objects.filter(tenant=self.tenant, step=assembly).count(), **fields)
        else:
            Substep.objects.filter(pk=substep.pk).update(**fields)

        draft = self._draft(process, users)
        self.log(f"  Assembly asks '{SUBSTEP_TITLE}' used?; draft "
                 f"'{draft.name if draft else '-'}' has an optional substep to refuse it on")
        return {"substep": substep, "draft": draft}

    def _draft(self, process, users):
        """A DRAFT copy of Injector Build whose Assembly, forked for the draft (the
        approved route keeps its own), carries one optional substep."""
        from Tracker.models import Processes, Substep
        from Tracker.services.mes.processes import duplicate_process
        from Tracker.services.mes.steps import create_new_step_version
        from .routes import route_steps

        name = f"{process.name}{DRAFT_SUFFIX}"
        draft = Processes.objects.filter(tenant=self.tenant, name=name).first()
        if draft is not None:
            return draft
        admin = (users or {}).get("by_email", {}).get("admin@demo.ambac.com")
        draft = duplicate_process(process, user=admin, name_suffix=DRAFT_SUFFIX)
        assembly = route_steps(draft).get("Assembly")
        forked = create_new_step_version(
            assembly, user=admin, process=draft,
            change_description="Authoring draft: an optional seat-dressing substep.")
        Substep.objects.create(
            tenant=self.tenant, step=forked, title=OPTIONAL_TITLE, is_optional=True,
            order=Substep.objects.filter(step=forked).count(), scope="sampled",
            body_blocks=_doc(_para("Only where the seat shows marks: dress it with the "
                                   "lapping tool, then clean.")))
        return draft
