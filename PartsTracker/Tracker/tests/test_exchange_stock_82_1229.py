"""A core rebuilt to stock is stock (user ruling 12/29): it leaves the order it came in
on (kept on the core as the order it was received for), and shipping it against an
exchange order puts it on that order — so delivery and the order book credit the order it
actually fulfils."""
from datetime import timedelta

from django.utils import timezone

from Tracker.models import Companies, OrderLine, Orders, PartTypes, WorkOrder
from Tracker.tests.base import TenantTestCase


class ExchangeStockTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.pt = PartTypes.objects.create(tenant=self.tenant_a, name="Inj82")
        self.acme = Companies.objects.create(tenant=self.tenant_a, name="Lakes 82", is_customer=True)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_orders', 'view_workorder', 'view_parts', 'view_customershipment', 'full_tenant_access'])

    def _order(self, name):
        o = Orders.objects.create(tenant=self.tenant_a, name=name, order_number=name, company=self.acme)
        OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt, quantity=1,
                                 due_date=timezone.localdate() + timedelta(days=5), fulfilment='EXCHANGE')
        return o

    def _rebuilt(self, order):
        from Tracker.services.reman.core_part import create_core
        from Tracker.services.reman.rebuild_execution import complete_rebuild
        # Rebuilt on the teardown order's work order, as a real one is.
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id=f"TD-{order.order_number}", quantity=1,
                                      related_order=order)
        core = create_core(tenant=self.tenant_a, core_type=self.pt, customer=self.acme, fulfilment_mode='EXCHANGE',
                           order=order, work_order=wo, status='IN_REBUILD', received_by=self.user_a,
                           received_date=timezone.localdate())
        return complete_rebuild(core, self.user_a)

    def test_a_core_rebuilt_to_stock_leaves_its_order_but_keeps_it_on_record(self):
        source = self._order("X82a")
        core = self._rebuilt(source)
        core.refresh_from_db()
        core.part.refresh_from_db()
        self.assertEqual(core.status, 'REBUILT_TO_STOCK')
        self.assertIsNone(core.part.order_id)
        self.assertEqual(core.received_for_order_id, source.id)

    def test_shipped_against_an_exchange_order_it_counts_for_that_order(self):
        from Tracker.services.mes.order_book import order_detail
        from Tracker.services.mes.shipping import ship
        source, exchange = self._order("X82b"), self._order("X82c")
        core = self._rebuilt(source)
        ship(tenant=self.tenant_a, user=self.user_a, parts=[core.part], customer=self.acme, order=exchange)
        core.part.refresh_from_db()
        self.assertEqual(core.part.order_id, exchange.id)
        # Read per order: the source order ended when its core went to stock.
        self.assertEqual(order_detail(exchange, self.user_a).row.progress.shipped, 1)
        self.assertEqual(order_detail(source, self.user_a).row.progress.shipped, 0)

    def test_the_source_order_still_counts_the_core_it_received(self):
        from Tracker.services.mes.order_book import order_detail
        source = self._order("X82d")
        self._rebuilt(source)
        row = order_detail(source, self.user_a).row
        self.assertNotIn("cores_missing", [b.kind for b in row.blockers])   # 1/1 received, still
