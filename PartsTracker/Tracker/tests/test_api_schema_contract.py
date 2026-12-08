"""API responses match schema.yaml — the contract the FE's generated client checks.

A response that doesn't match is a browser-only failure: backend tests read it as Python
and pass; tsc checks code against types, not responses; only the zod client compares the
response with the schema, and on a mismatch the page renders blank. 961fb311 shipped one:
MaterialLot.still_owed was a Decimal (a JSON number) under a DecimalField schema (a
string), and every delivery closed short showed an empty page.

`assert_matches_schema` validates a real response against its component in schema.yaml
(OpenAPI 3.0's `nullable` read as a null type). Add a case here for a serializer whose
method fields or computed values are new or changed.
"""
import functools
import os
from datetime import date, timedelta
from decimal import Decimal

import jsonschema
import yaml

from Tracker.tests.test_inventory_hunt_1208 import _CountFixture

SCHEMA = os.path.join(os.path.dirname(__file__), '..', '..', 'schema.yaml')


@functools.lru_cache(maxsize=1)
def _components():
    with open(SCHEMA, encoding='utf-8') as fh:
        return _as_json_schema(yaml.safe_load(fh)['components']['schemas'])


def _as_json_schema(node):
    """OpenAPI 3.0 → JSON Schema for what matters here: `nullable: true` → a null type
    (or a null branch for a $ref/allOf/oneOf), and refs pointed at `#/definitions`."""
    if isinstance(node, list):
        return [_as_json_schema(n) for n in node]
    if not isinstance(node, dict):
        return node
    out = {k: _as_json_schema(v) for k, v in node.items() if k != 'nullable'}
    if '$ref' in out:
        out['$ref'] = out['$ref'].replace('#/components/schemas/', '#/definitions/')
    if node.get('nullable'):
        if 'type' in out:
            out['type'] = [out['type'], 'null'] if isinstance(out['type'], str) else [*out['type'], 'null']
            if 'enum' in out:
                out['enum'] = [*out['enum'], None]
        else:
            out = {'anyOf': [out, {'type': 'null'}]}
    return out


def assert_matches_schema(test, data, component):
    defs = _components()
    schema = {**defs[component], 'definitions': defs}
    try:
        jsonschema.validate(data, schema)
    except jsonschema.ValidationError as e:
        test.fail(f"{component} response doesn't match schema.yaml at "
                  f"{'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}")


class MaterialLotContractTests(_CountFixture):

    def test_a_delivery_closed_short(self):
        """still_owed is a decimal string, as the schema says — not a JSON number."""
        from Tracker.services.mes.material_lot import receive_expected_lot, record_expected_receipt
        lot = record_expected_receipt(tenant=self.tenant, quantity=Decimal(50),
                                      promised_date=date.today() + timedelta(days=5),
                                      material=self.bar, unit_of_measure="ft", supplier=self.acme,
                                      erp_po_number="PO-C", erp_po_line="1")
        receive_expected_lot(lot, received_by=self.user, quantity=Decimal(40), remainder="CLOSED")
        res = self.client.get(f'/api/MaterialLots/{lot.id}/')
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertIsInstance(body['still_owed'], str)
        assert_matches_schema(self, body, 'MaterialLot')

    def test_a_lot_in_stock(self):
        lot = self._lot("CONTRACT-1", qty="25")
        res = self.client.get(f'/api/MaterialLots/{lot.id}/')
        self.assertEqual(res.status_code, 200, res.content)
        assert_matches_schema(self, res.json(), 'MaterialLot')


class CycleCountContractTests(_CountFixture):

    def test_a_submitted_count_with_a_line_left_alone(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.locations import move_lot, seed_location
        short = self._lot("CC-1", qty="10", where="Rack CC")
        moved = self._lot("CC-2", qty="10", where="Rack CC")
        seed_location(self.tenant, "Rack CC2")
        c = cc.start_count(self.tenant, self.user, location="Rack CC")
        cc.record_count(c, [{"kind": "LOT", "id": str(short.id), "counted": 7},
                            {"kind": "LOT", "id": str(moved.id), "counted": 0}])
        move_lot(moved, to="Rack CC2", user=self.user, reason="needed elsewhere")
        cc.submit_count(c, self.user)
        res = self.client.get(f'/api/CycleCounts/{c.id}/')
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertTrue(any(v['left_alone'] for v in body['variances']), "fixture: nothing left alone")
        assert_matches_schema(self, body, 'CycleCount')
