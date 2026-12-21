"""Batch 59 — status lists come from their meaning tables (2026-12-17).

Work-order and order statuses: models/order_status_meaning.py (24 hand pairs of
COMPLETED / CANCELLED and five hand "open" / "working" sets moved onto it). Part
statuses: models/part_status_meaning.py (test_part_status_lint, rebuilt on the same
engine). StatusLintEngineTests feeds the engine each shape the old regex lint missed in
the 12/17 pilot, so a shape it stops catching fails here even when the app has none left.
"""
import textwrap

from django.test import SimpleTestCase

from Tracker.tests.status_lint import (
    offences, offences_in_source, order_family, part_family, work_order_family,
)


class OrderStatusListLintTests(SimpleTestCase):

    def test_no_hand_written_work_order_status_lists(self):
        self.assertEqual(offences(work_order_family()), [],
                         "read models/order_status_meaning.py (WO_ENDED / WO_OPEN / "
                         "WO_WORKING, WorkOrder.is_ended / is_working, .open() / .ended())")

    def test_no_hand_written_order_status_lists(self):
        self.assertEqual(offences(order_family()), [],
                         "read models/order_status_meaning.py (ORDER_OPEN / ORDER_ENDED, "
                         "Orders.is_ended)")

    def test_every_status_is_in_the_tables(self):
        from Tracker.models import OrdersStatus, WorkOrderStatus
        from Tracker.models import order_status_meaning as m
        self.assertEqual(set(m.WORK_ORDER_STATUS_PROPERTIES), {c for c, _ in WorkOrderStatus.choices})
        self.assertEqual(set(m.ORDER_STATUS_PROPERTIES), {c for c, _ in OrdersStatus.choices})

    def test_open_and_ended_split_every_status(self):
        from Tracker.models import order_status_meaning as m
        self.assertEqual(m.WO_OPEN | m.WO_ENDED, frozenset(m.WORK_ORDER_STATUS_PROPERTIES))
        self.assertFalse(m.WO_OPEN & m.WO_ENDED)
        self.assertEqual(m.ORDER_OPEN | m.ORDER_ENDED, frozenset(m.ORDER_STATUS_PROPERTIES))
        self.assertFalse(m.ORDER_OPEN & m.ORDER_ENDED)


class LotStatusListLintTests(SimpleTestCase):
    """Batch 60: models/lot_status_meaning.py. Lots share `status` with other models and
    have no enum class, so their lists are found by the codes only lots use."""

    def test_no_hand_written_lot_status_lists(self):
        from Tracker.tests.status_lint import lot_family
        self.assertEqual(offences(lot_family()), [],
                         "read models/lot_status_meaning.py (ON_HAND, PENDING_DECISION, "
                         "ON_SITE, PRESENT, NEVER_HERE…); a transition's own from-statuses go "
                         "in lot_family's allowed with why")

    def test_every_status_is_in_the_table(self):
        from Tracker.models import MaterialLot
        from Tracker.models.lot_status_meaning import STATUS_PROPERTIES
        self.assertEqual(set(STATUS_PROPERTIES),
                         {c for c, _ in MaterialLot._meta.get_field("status").choices})

    def test_on_hand_and_incoming_stay_disjoint(self):
        from Tracker.models import lot_status_meaning as m
        self.assertFalse(m.ON_HAND - m.NOT_INCOMING)        # on hand is never "coming"
        self.assertEqual(m.ON_HAND, frozenset({"ACCEPTED", "IN_USE"}))

    def test_a_lot_list_is_found_by_its_own_codes(self):
        from Tracker.tests.status_lint import lot_family
        lot = lot_family()
        self.assertTrue(_flags('if lot.status in ("ACCEPTED", "IN_USE"):\n    pass\n', lot))
        self.assertTrue(_flags('X = ("ON_ORDER", "CANCELLED")\n', lot))
        self.assertTrue(_flags("q = qs.filter(held_from__in=('ACCEPTED', 'IN_USE'))\n", lot))
        # Codes lots share with others, alone: not attributed.
        self.assertFalse(_flags('X = ("SCRAPPED", "CANCELLED")\n', lot))


class CoreStageListLintTests(SimpleTestCase):
    """Batch 60: models/core_stage_meaning.py (the sets that lived in reman core,
    core_part, demand and recovery, and nine hand tuples)."""

    def test_no_hand_written_core_stage_lists(self):
        from Tracker.tests.status_lint import core_family
        self.assertEqual(offences(core_family()), [],
                         "read models/core_stage_meaning.py (UNOPENED, PLANNED, BUILT, "
                         "RETURNING, ENDED, GONE…)")

    def test_every_stage_is_in_the_table(self):
        from Tracker.models import Core
        from Tracker.models.core_stage_meaning import STAGE_PROPERTIES
        self.assertEqual(set(STAGE_PROPERTIES),
                         {c for c, _ in Core._meta.get_field("status").choices})

    def test_a_stage_list_is_found_by_its_own_codes(self):
        from Tracker.tests.status_lint import core_family
        core = core_family()
        self.assertTrue(_flags("ok = core.status in ('REBUILT', 'DECLINED')\n", core))
        self.assertTrue(_flags("X = frozenset({'IN_REBUILD', 'AWAITING_AUTHORISATION'})\n", core))
        self.assertFalse(_flags("X = ('RETURNED', 'SHIPPED')\n", core))   # shared with others


class CapaStatusListLintTests(SimpleTestCase):
    """Batch 60: CAPA's open / ended is the model's (CAPA_ENDED_STATUSES, is_open,
    `.open()`), read against the computed status. Four overdue readers spelled it four
    ways and all counted a cancelled CAPA."""

    def test_no_hand_written_capa_status_lists(self):
        from Tracker.tests.status_lint import capa_family
        self.assertEqual(offences(capa_family()), [],
                         "use CAPA.is_open / CAPA.objects…open() (CAPA_ENDED_STATUSES)")

    def test_a_capa_list_is_found(self):
        from Tracker.tests.status_lint import capa_family
        capa = capa_family()
        self.assertTrue(_flags("ok = capa.computed_status in [CapaStatus.OPEN, CapaStatus.IN_PROGRESS]\n", capa))
        self.assertTrue(_flags("X = (CapaStatus.CLOSED, CapaStatus.CANCELLED)\n", capa))
        # The transition map is a dict: its lists are the action's own rule.
        self.assertFalse(_flags("T = {CapaStatus.OPEN: [CapaStatus.IN_PROGRESS, CapaStatus.CANCELLED]}\n", capa))


def _capa_status_filters(text):
    """Lines filtering or excluding a CAPA queryset on its stored `status` — a
    hand-written "CAPA open" (or closed) rule. CAPA's codes are shared with other enums,
    so the code engine can't see these; the CAPA query root can."""
    import ast as _ast
    out = []
    lines = text.splitlines()

    def rooted_at_capa(node):
        while True:
            if isinstance(node, _ast.Call):
                f = node.func
                if (isinstance(f, _ast.Attribute) and f.attr == "qs_for_user" and node.args
                        and isinstance(node.args[0], _ast.Name) and node.args[0].id == "CAPA"):
                    return True
                node = f.value if isinstance(f, _ast.Attribute) else None
            elif isinstance(node, _ast.Attribute):
                if (isinstance(node.value, _ast.Name) and node.value.id == "CAPA"
                        and node.attr in ("objects", "unscoped", "all_tenants")):
                    return True
                node = node.value
            else:
                return False

    for n in _ast.walk(_ast.parse(text)):
        if (isinstance(n, _ast.Call) and isinstance(n.func, _ast.Attribute)
                and n.func.attr in ("filter", "exclude")
                and any(k.arg in ("status", "status__in") for k in n.keywords)
                and rooted_at_capa(n.func.value)):
            out.append(f"{n.lineno}: {lines[n.lineno - 1].strip()}")
    return out


def _capa_status_compares(text):
    """Lines comparing a CAPA's stored `status` in plain Python — `capa.status in (...)`,
    `self.capa.status == 'CLOSED'` — or any `.status` against exactly CAPA's ended pair
    ('CLOSED', 'CANCELLED'). The rule is CAPA.is_open / CAPA_ENDED_STATUSES."""
    import ast as _ast
    out = []
    lines = text.splitlines()
    ended = {"CLOSED", "CANCELLED"}
    for n in _ast.walk(_ast.parse(text)):
        if not (isinstance(n, _ast.Compare) and isinstance(n.left, _ast.Attribute)
                and n.left.attr == "status"):
            continue
        owner = _ast.unparse(n.left.value).lower()
        codes = set()
        for c in n.comparators:
            for e in ([c] if isinstance(c, _ast.Constant) else
                      getattr(c, "elts", [])):
                if isinstance(e, _ast.Constant) and isinstance(e.value, str):
                    codes.add(e.value)
        if (owner.endswith("capa") and codes) or (codes and codes == ended):
            out.append(f"{n.lineno}: {lines[n.lineno - 1].strip()}")
    return out


class CapaStoredStatusLintTests(SimpleTestCase):
    """Batch 62: "CAPA open" filters by stored status excluded CLOSED only — a cancelled
    CAPA counted active and overdue on the dashboard, in My Assigned and the reminders.
    The rule is CAPA.objects…open() (stored and computed status)."""

    def test_no_capa_status_filter_outside_the_model(self):
        from Tracker.tests.status_lint import _app_files
        found = []
        for rel, text in _app_files():
            if rel == "models/qms.py":
                continue   # the home: CapaQuerySet.open
            found += [f"{rel}:{h}" for h in _capa_status_filters(text)]
        self.assertEqual(found, [], "A CAPA status filter by hand — use CAPA.objects…open()")

    def test_it_sees_the_shapes_it_replaced(self):
        for src in (
            "x = self.qs_for_user(CAPA).filter(archived=False).exclude(status='CLOSED').count()\n",
            "x = CAPA.objects.filter(tenant=t).exclude(status__in=['CLOSED', 'CANCELLED'])\n",
            "x = CAPA.all_tenants.filter(status='OPEN')\n",
        ):
            self.assertTrue(_capa_status_filters(src), src)
        self.assertFalse(_capa_status_filters("x = CAPA.objects.open().filter(assigned_to=u)\n"))
        self.assertFalse(_capa_status_filters("x = NCR.objects.filter(status='CLOSED')\n"))

    def test_no_capa_status_compare_outside_the_model(self):
        from Tracker.tests.status_lint import _app_files
        found = []
        for rel, text in _app_files():
            if rel == "models/qms.py":
                continue   # the home: CAPA.is_open, CAPA_ENDED_STATUSES
            found += [f"{rel}:{h}" for h in _capa_status_compares(text)]
        self.assertEqual(found, [], "A CAPA status compared by hand — use CAPA.is_open")

    def test_the_compare_lint_sees_the_python_copies(self):
        for src in ("f = lambda o: o.status in ('CLOSED', 'CANCELLED')\n",
                    "if capa is not None and capa.status in ('CLOSED', 'CANCELLED'): pass\n",
                    "if self.capa.status == 'OPEN': pass\n"):
            self.assertTrue(_capa_status_compares(src), src)
        self.assertFalse(_capa_status_compares("if ncr.status == 'CLOSED': pass\n"))
        self.assertFalse(_capa_status_compares("if capa.is_open: pass\n"))


def _flags(src, family, rel="services/example.py"):
    return offences_in_source(rel, textwrap.dedent(src), family)


class StatusLintEngineTests(SimpleTestCase):
    """Each shape below slipped past the regex part-status lint (12/17 pilot)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.part, cls.wo, cls.order = part_family(), work_order_family(), order_family()

    def test_a_module_constant_of_part_only_codes(self):
        # cycle_count GONE, shipping FROM_STOCK / NOT_SHIPPABLE, order_book HELD
        self.assertTrue(_flags('GONE = ("SCRAPPED", "CANCELLED", "SHIPPED", "DISMANTLED")\n', self.part))
        self.assertTrue(_flags('FROM_STOCK = ("IN_STOCK", "AWAITING_PICKUP")\n', self.part))
        self.assertTrue(_flags('HELD = frozenset({"ON_HOLD", "QUARANTINED"})\n', self.part))

    def test_a_list_read_through_another_name(self):
        # viewsets/mes_lite `status_val in (...)`
        self.assertTrue(_flags('''
            def f(r):
                status_val = r["part_status"]
                return status_val in ("REWORK_NEEDED", "REWORK_IN_PROGRESS")
        ''', self.part))

    def test_a_list_split_over_lines(self):
        self.assertTrue(_flags('''
            def f(qs):
                return qs.filter(part_status__in=[
                    "PENDING",
                    "IN_PROGRESS",
                ])
        ''', self.part))

    def test_a_choices_list_for_a_template(self):
        # template_generator's offered part statuses
        self.assertTrue(_flags('CHOICES = ["PENDING", "IN_PROGRESS", "IN_STOCK", "AWAITING_PICKUP"]\n',
                               self.part))

    def test_set_arithmetic_on_the_table(self):
        # `DISCARDED | {COMPLETED}` — through the module, or a name imported from it
        self.assertTrue(_flags('''
            from Tracker.models import part_status_meaning as status_meaning
            X = status_meaning.DISCARDED | {"COMPLETED"}
        ''', self.part))
        self.assertTrue(_flags('''
            from Tracker.models.part_status_meaning import DISCARDED
            X = DISCARDED | {"COMPLETED"}
        ''', self.part))
        self.assertTrue(_flags('''
            from . import part_status_meaning
            X = part_status_meaning.UNDER_A_HOLD | part_status_meaning.ENDED
        ''', self.part))

    def test_enum_members_anywhere(self):
        self.assertTrue(_flags('X = (PartsStatus.SHIPPED, PartsStatus.SCRAPPED)\n', self.part))
        self.assertTrue(_flags('X = [WorkOrderStatus.COMPLETED, WorkOrderStatus.CANCELLED]\n', self.wo))

    def test_work_order_and_order_lists_against_their_field(self):
        self.assertTrue(_flags("ok = wo.workorder_status in ('COMPLETED', 'CANCELLED')\n", self.wo))
        self.assertTrue(_flags("q = qs.exclude(work_order__workorder_status__in=['COMPLETED', 'CANCELLED'])\n",
                               self.wo))
        self.assertTrue(_flags('''
            LIVE = ('PENDING', 'IN_PROGRESS', 'ON_HOLD')
            q = qs.filter(workorder_status__in=LIVE)
        ''', self.wo))
        self.assertTrue(_flags("q = qs.exclude(order__order_status__in=['COMPLETED', 'CANCELLED'])\n",
                               self.order))
        self.assertTrue(_flags("x = r['order__order_status'] in ('COMPLETED', 'CANCELLED')\n", self.order))

    def test_what_isnt_a_status_list(self):
        # Shared codes alone, with no field: could be any enum's.
        self.assertFalse(_flags("X = ('COMPLETED', 'CANCELLED')\n", self.part))
        self.assertFalse(_flags("X = ('COMPLETED', 'CANCELLED')\n", self.wo))
        # A map of codes to labels or colours.
        self.assertFalse(_flags('COLOURS = {"IN_STOCK": "green", "QUARANTINED": "red"}\n', self.part))
        # A choices member: code and label.
        self.assertFalse(_flags('''
            class OrdersStatus(models.TextChoices):
                RFI = 'RFI', 'RFI'
        ''', self.order))
        # The home itself.
        self.assertFalse(_flags('X = ("IN_STOCK", "AWAITING_PICKUP")\n', self.part,
                                rel="models/part_status_meaning.py"))

    def test_part_only_codes_are_computed_not_listed(self):
        self.assertIn("QUARANTINED", self.part.specific)
        self.assertIn("IN_STOCK", self.part.specific)
        self.assertNotIn("COMPLETED", self.part.specific)   # work orders use it too
        self.assertEqual(self.order.specific, frozenset({"RFI"}))
