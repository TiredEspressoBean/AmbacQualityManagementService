"""Reman round 6 follow-up — 2026-12-17. Failed on batch 52's code (633854d5): on a route
that marks no teardown end, a teardown closed by hand mid-route still walked the unit
through the rest of its teardown as IN_REBUILD. It now refuses until the route is marked
or the teardown is finished."""
from django.core.exceptions import ValidationError

from Tracker.tests.test_reman_r4_1216 import _Pool


class UnmarkedRouteTests(_Pool):

    def _route(self, terminal):
        from Tracker.models import ProcessStep, StepEdge, Steps
        from Tracker.models.mes_lite import EdgeType
        steps = {}
        for i, name in enumerate(("Strip", "Grade", "Build"), 1):
            steps[name] = Steps.objects.create(tenant=self.tenant, part_type=self.core_type, name=name,
                                               is_terminal=(terminal and name == "Grade"))
            ProcessStep.objects.create(process=self.reman_proc, step=steps[name], order=i,
                                       is_entry_point=(i == 1))
        for a, b in [("Strip", "Grade"), ("Grade", "Build")]:
            StepEdge.objects.create(process=self.reman_proc, from_step=steps[a], to_step=steps[b],
                                    edge_type=EdgeType.DEFAULT)
        return steps

    def _closed_by_hand_at(self, step):
        from Tracker.models import Parts
        from Tracker.services.reman.core import override_teardown_completion
        core = self._rebuild(cores=1, status="IN_DISASSEMBLY").cores.get()
        Parts.objects.filter(pk=core.part_id).update(step=step)
        core.refresh_from_db()
        override_teardown_completion(core, self.user, "Stripped on the bench, no route")
        core.refresh_from_db()
        return core

    def test_an_unmarked_route_refuses_a_teardown_closed_by_hand(self):
        from Tracker.services.reman.release import release_core_to_rebuild
        steps = self._route(terminal=False)
        core = self._closed_by_hand_at(steps["Strip"])
        with self.assertRaisesMessage(ValidationError, "doesn't mark where teardown ends"):
            release_core_to_rebuild(core, self.user)

    def test_a_route_whose_only_terminal_is_its_end_releases_after_where_the_unit_stands(self):
        # The demo reman route's shape: teardown then rebuild on one line, "Complete" the
        # only terminal step, the unit standing on Grading after its teardown. Read as
        # teardown's end, Complete had nothing after it and release refused every unit.
        from Tracker.models import Parts, ProcessStep, StepEdge, Steps
        from Tracker.models.mes_lite import EdgeType
        from Tracker.services.reman.release import release_core_to_rebuild
        names = ("Receiving", "Disassembly", "Grading", "Cleaning", "Complete")
        steps = {}
        for i, name in enumerate(names, 1):
            steps[name] = Steps.objects.create(tenant=self.tenant, part_type=self.core_type, name=name,
                                               is_terminal=(name == "Complete"))
            ProcessStep.objects.create(process=self.reman_proc, step=steps[name], order=i,
                                       is_entry_point=(i == 1))
        for a, b in zip(names, names[1:]):
            StepEdge.objects.create(process=self.reman_proc, from_step=steps[a], to_step=steps[b],
                                    edge_type=EdgeType.DEFAULT)
        core = self._rebuild(cores=1, status="DISASSEMBLED").cores.get()
        Parts.objects.filter(pk=core.part_id).update(step=steps["Grading"])
        core.refresh_from_db()
        release_core_to_rebuild(core, self.user)
        self.assertEqual(Parts.objects.get(pk=core.part_id).step_id, steps["Cleaning"].pk)

    def test_a_marked_route_still_releases_after_the_segment(self):                   # guard
        from Tracker.models import Parts
        from Tracker.services.reman.release import release_core_to_rebuild
        steps = self._route(terminal=True)
        core = self._closed_by_hand_at(steps["Strip"])
        release_core_to_rebuild(core, self.user)
        self.assertEqual(Parts.objects.get(pk=core.part_id).step_id, steps["Build"].pk)
