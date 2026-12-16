"""Batch 34b — scrap by stage, structured scrap reasons, customer release and contract
destruction (user rulings 2026-12-15).

- Working stages and DECLINED scrap directly; REBUILT / REBUILT_TO_STOCK only through
  a nonconformance with a SCRAP disposition; gone stages not at all.
- Every core scrap has a category; NONCONFORMANCE and CONTRACT_DESTRUCTION are set by
  the system.
- A customer may release a declined unit: it becomes ours, is harvested (good parts
  into the pool, unreserved) or scrapped whole.
- An order that requires destruction: a released unit is destroyed, never harvested,
  with a destruction record, and what was taken out of it goes with it.
"""
from datetime import date

from django.core.exceptions import ValidationError

from Tracker.tests.base import make_disposition
from Tracker.tests.test_reman import RepairRoutingTests


class _Fixture(RepairRoutingTests):

    def _declined(self, *, destroy=False):
        """The fixture's customer unit, declined, on an order (destroy per contract or
        not), with its nozzle already accepted to stock — reserved to it."""
        from Tracker.models import Core, Orders, Parts
        from Tracker.services.reman.harvested_component import accept_component_to_inventory
        # Accepted before the unit went on its order: a component of a unit its order
        # requires destroyed isn't accepted at all (accept_refusal, batch 39).
        self.accepted = accept_component_to_inventory(self.hc, self.user_a, transfer_life=False)
        order = Orders.objects.create(tenant=self.tenant_a, name='Repair order',
                                      destroy_unreturned_units=destroy)
        Parts.objects.filter(pk=self.core.part_id).update(order=order)
        self.core.part.refresh_from_db()
        self.assertEqual(self.accepted.reserved_for_core_id, self.core.id)
        Core.objects.filter(pk=self.core.pk).update(status='DECLINED')
        self.core.refresh_from_db()
        return self.core

    def _release(self, core):
        from Tracker.services.reman.release import record_customer_release
        return record_customer_release(core, self.user_a, contact='J. Buyer',
                                       reference='Email 12/15')


class ScrapByStageTests(_Fixture):

    def test_a_working_stage_scrap_needs_a_category(self):
        from Tracker.services.reman.core import scrap_core
        with self.assertRaises(ValueError):
            scrap_core(self.core, reason="Cracked body")
        scrap_core(self.core, reason="Cracked body", category='DAMAGED_AT_TEARDOWN')
        self.core.refresh_from_db()
        self.assertEqual((self.core.status, self.core.scrap_reason_category, self.core.scrap_note),
                         ('SCRAPPED', 'DAMAGED_AT_TEARDOWN', 'Cracked body'))

    def test_other_needs_a_note_and_system_categories_cant_be_chosen(self):
        from Tracker.services.reman.core import scrap_core
        with self.assertRaises(ValueError):
            scrap_core(self.core, category='OTHER')
        with self.assertRaises(ValueError):
            scrap_core(self.core, reason="x", category='NONCONFORMANCE')

    def test_a_rebuilt_unit_scraps_only_by_a_disposition(self):
        from Tracker.models import Core, PartsStatus
        from Tracker.services.qms.disposition import apply_disposition_to_part
        from Tracker.services.reman.core import scrap_core
        Core.objects.filter(pk=self.core.pk).update(status='REBUILT')
        self.core.refresh_from_db()
        with self.assertRaises(ValueError):
            scrap_core(self.core, reason="Dropped", category='HANDLING_OR_STORAGE')
        part = self.core.part
        part.refresh_from_db()
        disposition = make_disposition(tenant=self.tenant_a, part=part,
                                       disposition_type='SCRAP', description='Dropped in dispatch')
        apply_disposition_to_part(disposition, user=self.user_a)
        self.core.refresh_from_db()
        self.assertEqual((self.core.status, self.core.scrap_reason_category, self.core.scrap_ncr_id),
                         ('SCRAPPED', 'NONCONFORMANCE', disposition.ncr_id))
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SCRAPPED)


class CustomerReleaseTests(_Fixture):

    def test_a_released_unit_harvests_into_the_pool(self):
        from Tracker.models import HarvestedComponent
        from Tracker.services.reman.release import release_core_to_inventory
        core = self._declined()
        second = HarvestedComponent.objects.create(
            tenant=self.tenant_a, core=core, component_type=self.nozzle,
            condition_grade='B', disassembled_by=self.user_a)
        self._release(core)
        core.refresh_from_db()
        self.assertFalse(core.returns_to_customer)
        core, accepted = release_core_to_inventory(core, self.user_a)
        self.assertEqual(core.status, 'HARVESTED')
        self.accepted.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual([p.reserved_for_core_id for p in accepted], [None])
        self.assertEqual(accepted[0].id, second.component_part_id)
        self.assertIsNone(self.accepted.reserved_for_core_id)
        self.assertEqual(core.customer_release_outcome, 'harvested')

    def test_release_needs_who_and_a_reference(self):
        from Tracker.services.reman.release import record_customer_release
        core = self._declined()
        with self.assertRaises(ValidationError):
            record_customer_release(core, self.user_a, contact='J. Buyer', reference='')

    def test_a_released_unit_scrapped_whole_needs_a_category(self):
        from Tracker.services.reman.core import scrap_core
        core = self._release(self._declined())
        with self.assertRaises(ValueError):
            scrap_core(core)
        scrap_core(core, reason="Not worth harvesting", category='CUSTOMER_INSTRUCTION')
        core.refresh_from_db()
        self.assertEqual(core.customer_release_outcome, 'scrapped')


class ContractDestructionTests(_Fixture):

    def test_a_destroy_order_refuses_harvest(self):
        from Tracker.services.reman.release import release_core_to_inventory
        core = self._release(self._declined(destroy=True))
        with self.assertRaises(ValidationError):
            release_core_to_inventory(core, self.user_a)

    def test_destruction_needs_its_record_and_takes_what_came_out(self):
        from Tracker.models import PartsStatus
        from Tracker.services.reman.core import scrap_core
        core = self._release(self._declined(destroy=True))
        self.accepted.refresh_from_db()
        self.assertEqual(self.accepted.reserved_for_core_id, core.id)   # still theirs
        with self.assertRaises(ValueError):
            scrap_core(core, category='OTHER', reason='x', user=self.user_a)
        scrap_core(core, user=self.user_a,
                   destruction={'method': 'CRUSHED', 'on': date(2026, 12, 15), 'witness': 'Ken'})
        core.refresh_from_db()
        self.assertEqual((core.scrap_reason_category, core.destruction_method, core.destroyed_by_id),
                         ('CONTRACT_DESTRUCTION', 'CRUSHED', self.user_a.id))
        self.accepted.refresh_from_db()
        self.assertEqual(self.accepted.part_status, PartsStatus.SCRAPPED)
        self.assertEqual(core.customer_release_outcome, 'destroyed per contract')

    def test_the_certificate_prints_only_for_a_destroyed_unit(self):
        from Tracker.reports.adapters.certificate_of_destruction import (
            CoreDestroyedParamsSerializer, build_certificate_of_destruction_context)
        from Tracker.services.reman.core import scrap_core
        core = self._release(self._declined(destroy=True))
        self.user_a.tenant = self.tenant_a
        params = CoreDestroyedParamsSerializer(data={'core_id': str(core.id)},
                                               context={'user': self.user_a})
        self.assertFalse(params.is_valid())
        scrap_core(core, user=self.user_a, destruction={'method': 'CUT'})
        params = CoreDestroyedParamsSerializer(data={'core_id': str(core.id)},
                                               context={'user': self.user_a})
        self.assertTrue(params.is_valid(), params.errors)
        core.refresh_from_db()
        ctx = build_certificate_of_destruction_context(core, self.tenant_a, self.user_a)
        self.assertEqual((ctx.method, ctx.release_reference, len(ctx.components)),
                         ('Cut', 'Email 12/15', 1))


# --- Batch 34c (user rulings 12/15): destruction on every scrap; no silent OTHER --------------

class DestructionOnEveryScrapTests(_Fixture):

    def _destroy_order(self):
        from Tracker.models import Orders, Parts
        order = Orders.objects.create(tenant=self.tenant_a, name='Destroy order',
                                      destroy_unreturned_units=True)
        Parts.objects.filter(pk=self.core.part_id).update(order=order)
        self.core.refresh_from_db()

    def test_a_working_stage_scrap_needs_the_record_and_keeps_its_reason(self):
        from Tracker.services.reman.core import scrap_core
        self._destroy_order()
        with self.assertRaises(ValueError):
            scrap_core(self.core, reason="Cracked", category='DAMAGED_AT_TEARDOWN', user=self.user_a)
        scrap_core(self.core, reason="Cracked", category='DAMAGED_AT_TEARDOWN', user=self.user_a,
                   destruction={'method': 'DRILLED'})
        self.core.refresh_from_db()
        self.assertEqual((self.core.scrap_reason_category, self.core.destruction_method),
                         ('DAMAGED_AT_TEARDOWN', 'DRILLED'))

    def test_a_disposition_scrap_needs_the_record_too(self):
        from Tracker.services.qms.disposition import decide_disposition
        self._destroy_order()
        part = self.core.part
        part.refresh_from_db()
        disposition = make_disposition(tenant=self.tenant_a, part=part, description='Cracked body')
        with self.assertRaises(ValueError):
            decide_disposition(disposition, disposition_type='SCRAP', authorized_by=self.user_a)
        self.core.refresh_from_db()
        self.assertEqual((self.core.status, self.core.destruction_method), ('IN_REBUILD', ''))
        disposition.refresh_from_db()
        decide_disposition(disposition, disposition_type='SCRAP', authorized_by=self.user_a,
                           destruction={'method': 'CRUSHED'})
        self.core.refresh_from_db()
        self.assertEqual((self.core.status, self.core.scrap_reason_category, self.core.destruction_method),
                         ('SCRAPPED', 'NONCONFORMANCE', 'CRUSHED'))

    def test_a_generic_scrap_of_a_core_needs_a_category(self):
        from Tracker.services.mes.part_status import scrap_part
        part = self.core.part
        part.refresh_from_db()
        with self.assertRaises(ValueError):
            scrap_part(part, reason="Dropped off the cart", user=self.user_a)
        scrap_part(part, reason="Dropped off the cart", user=self.user_a,
                   core_scrap={'category': 'HANDLING_OR_STORAGE'})
        self.core.refresh_from_db()
        self.assertEqual(self.core.scrap_reason_category, 'HANDLING_OR_STORAGE')
