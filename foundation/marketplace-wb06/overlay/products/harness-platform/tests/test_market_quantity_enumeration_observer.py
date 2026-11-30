"""Unfiltered return-collection evidence is distinct from calendar completeness."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from acceptance import market_quantity_live as live
from platform_core import market_quantity as q
from platform_core import market_quantity_providers as providers
from tests import test_market_quantity_wb06_observer as wb06_tests
from tests.fixtures import market_quantity_cases as fixtures


def context(template):
    return fixtures.context_for(template, **{"from": "", "to": "", "history_enumeration": "all_available"})


def request(template, cursor=None):
    shared = {"stage": "list", "generate": False, "download": False}
    if template == "OZ-04":
        return {**shared, "method": "POST", "url": "https://api-seller.ozon.ru/v1/returns/list", "params": None,
                "json": {"limit": 500, "last_id": cursor or 0}}
    return {**shared, "method": "GET", "url": "https://api.partner.market.yandex.ru/v2/campaigns/123/returns", "json": None,
            "params": {"limit": 100, **({"pageToken": cursor} if cursor is not None else {})}}


def fixture_context(template):
    c = context(template)
    if template == "OZ-04":
        c["return_pages"] = [[fixtures.ozon_return()],
                             [fixtures.ozon_return(id=8002, exemplars=[{"exemplar_id": 6002}])]]
    else:
        c["return_pages"] = [[fixtures.yandex_return(c, creationDate="2011-01-01T12:00:00+03:00", updateDate="2011-01-02T12:00:00+03:00")],
                             [fixtures.yandex_return(c, id=8002, orderId=9002)]]
    return c


def pages(template):
    c = fixture_context(template)
    specs = [request(template), request(template, 8001 if template == "OZ-04" else "synthetic-return-page-1")]
    return [live.wire_quantities(template, spec, fixtures.response_for(template, spec, c), c) for spec in specs]


class ReturnEnumerationWireObserver(unittest.TestCase):
    def test_ozon_official_and_legacy_unit_namespaces_are_not_equal_aliases(self):
        spec, c = request("OZ-04"), context("OZ-04")
        raw = {"status_code": 200, "payload": {"returns": [fixtures.ozon_return()], "has_next": False}}
        observed = live.wire_quantities("OZ-04", spec, raw, c)
        self.assertEqual(observed["status"], "OBSERVED")
        local = {"scheme": "FBO", "event_id": "8001", "sku": "101", "unit_ids": ["7001"],
                 "unit_id_kind": "ozon_return_exemplar_id", "unit_identity_pairs": [{"id": "7001", "exemplar_id": "6001"}]}
        expected = {"rows": [live._ozon_unit_fingerprint(local)]}
        self.assertTrue(live.reconcile_ozon_unit_observations([observed], expected)["unit_namespaces_and_pairs_equal"])
        wrong = {**local, "unit_ids": ["6001"], "unit_id_kind": "ozon_legacy_exemplar_id"}
        self.assertFalse(live.reconcile_ozon_unit_observations([observed], {"rows": [live._ozon_unit_fingerprint(wrong)]})["unit_namespaces_and_pairs_equal"])
        for exemplar, kind, unit in (({"id": 7001}, "ozon_return_exemplar_id", "7001"),
                                     ({"id": 7001, "exemplar_id": 0}, "ozon_return_exemplar_id", "7001"),
                                     ({"id": 7001, "exemplar_id": "0"}, "ozon_return_exemplar_id", "7001"),
                                     ({"exemplar_id": 6001}, "ozon_legacy_exemplar_id", "6001")):
            raw["payload"]["returns"][0]["exemplars"] = [exemplar]
            observed = live.wire_quantities("OZ-04", spec, raw, c)
            local.update(unit_ids=[unit], unit_id_kind=kind, unit_identity_pairs=[])
            self.assertTrue(live.reconcile_ozon_unit_observations([observed], {"rows": [live._ozon_unit_fingerprint(local)]})["unit_namespaces_and_pairs_equal"])
        invalid = ([{}], [{"id": 0, "exemplar_id": 6001}], [{"exemplar_id": 0}], [{"id": 7001, "exemplar_id": False}],
                   [{"id": 7001, "exemplar_id": "unknown"}], [{"id": 7001}, {"exemplar_id": 6002}], [{"id": 7001}, {"id": 7001}])
        for exemplars in invalid:
            raw["payload"]["returns"][0]["exemplars"] = exemplars
            raw["payload"]["returns"][0]["product"]["quantity"] = len(exemplars)
            self.assertEqual(live.wire_quantities("OZ-04", spec, raw, c)["status"], "UNSUPPORTED_WIRE_SCHEMA")

    def test_unfiltered_page_chain_is_independent_and_has_no_historical_zero_claim(self):
        for template in ("OZ-04", "YM-04"):
            with self.subTest(template=template), patch.object(providers, "consume", side_effect=AssertionError("product parser used")):
                observations = pages(template)
                self.assertTrue(all(item["status"] == "OBSERVED" for item in observations))
                proof = live.reconcile_return_collection(observations)
                self.assertTrue(proof["available_collection_complete"])
                self.assertEqual(proof["collection_scope"], "all_available")
                self.assertEqual(proof["collection_pages"], 2)
                self.assertFalse(proof["calendar_complete"])
                encoded = json.dumps(observations)
                for value in ("synthetic-return-page-1", "buyer-data-must-not-survive", "999999", "2011-01-01"):
                    self.assertNotIn(value, encoded)

    def test_any_filter_or_mixed_date_scope_cannot_be_full_collection_evidence(self):
        for template in ("OZ-04", "YM-04"):
            c = context(template)
            spec = request(template)
            response = fixtures.response_for(template, spec, c)
            key = "json" if template == "OZ-04" else "params"
            filters = ("filter", "return_schema", "order_id") if template == "OZ-04" else ("fromDate", "toDate", "type", "status")
            for field in filters:
                with self.subTest(template=template, filter=field):
                    bad = deepcopy(spec); bad[key][field] = {}
                    observed = live.wire_quantities(template, bad, response, c)
                    self.assertEqual(observed["status"], "UNSUPPORTED_WIRE_SCHEMA")
            bounded = {**c, "from": "2026-10-01", "to": "2026-10-30"}
            self.assertEqual(live.wire_quantities(template, spec, response, bounded)["status"], "UNSUPPORTED_WIRE_SCHEMA")

    def test_strict_terminal_cursor_types_and_chain_gaps(self):
        for template in ("OZ-04", "YM-04"):
            observations = pages(template)
            for incomplete in ([], observations[:1], observations[1:], observations+observations[1:], [observations[0], observations[0], observations[1]]):
                with self.subTest(template=template, page_count=len(incomplete)):
                    proof = live.reconcile_return_collection(incomplete)
                    self.assertFalse(proof["available_collection_complete"])
                    self.assertTrue(proof["collection_problems"])
            spec = request(template)
            for bad_cursor in ((None, "false", [], {}, 1.0) if template == "OZ-04" else (None, "", True, [], {}, 1.0)):
                response = fixtures.response_for(template, spec, context(template))
                if template == "OZ-04":
                    response["payload"]["has_next"] = bad_cursor
                else:
                    response["payload"]["result"]["paging"] = {"nextPageToken": bad_cursor}
                self.assertEqual(live.wire_quantities(template, spec, response, context(template))["status"], "UNSUPPORTED_WIRE_SCHEMA")

    def test_empty_unfiltered_collection_is_not_a_date_retention_claim(self):
        for template in ("OZ-04", "YM-04"):
            c = {**context(template), "return_pages": [[]]}
            spec = request(template)
            result = live.wire_quantities(template, spec, fixtures.response_for(template, spec, c), c)
            self.assertEqual(result["status"], "OBSERVED")
            proof = live.reconcile_return_collection([result])
            self.assertTrue(proof["available_collection_complete"])
            self.assertFalse(proof["calendar_complete"])
            self.assertTrue(all(value == 0 for value in result["metrics"].values()))


class ReturnEnumerationHTTPObserver(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = wb06_tests.WB06HTTPObserver.asyncSetUp
    asyncTearDown = wb06_tests.WB06HTTPObserver.asyncTearDown
    create = wb06_tests.WB06HTTPObserver.create
    job = wb06_tests.WB06HTTPObserver.job
    step = wb06_tests.WB06HTTPObserver.step
    finish = wb06_tests.WB06HTTPObserver.finish

    async def test_actual_http_full_collection_keeps_old_rows_and_scoped_receipts(self):
        for template in ("OZ-04", "YM-04"):
            with self.subTest(template=template):
                c = fixture_context(template)
                jid, _, _ = self.create(template, context=c)
                done = await self.finish(jid)
                self.assertEqual(done["state"], "ready", done)
                self.assertEqual((done["since"], done["until"]), ("", ""))
                self.assertEqual(done["requests"], 2)
                totals = live.quantity_totals(self.identity._db, done)
                proof = live.reconcile_wire(self.identity._db, done, self.backend.events, totals)
                self.assertEqual(proof["status"], "MATCH", proof)
                self.assertTrue(proof["available_collection_complete"])
                self.assertFalse(proof["calendar_complete"])
                self.assertEqual(proof["collection_pages"], 2)
                self.assertEqual(totals["comparable_metrics"]["return_event.rows"], 2)
        self.assertEqual(self.lab.errors, [])

    async def test_empty_available_collection_has_no_calendar_zero_receipt(self):
        for template in ("OZ-04", "YM-04"):
            with self.subTest(template=template):
                c = {**context(template), "return_pages": [[]]}
                jid, _, sid = self.create(template, context=c)
                done = await self.finish(jid)
                self.assertEqual(done["state"], "ready", done)
                with q.local(self.identity._db, self.ws, done["provider"]) as db:
                    coverage = [json.loads(body) for body, in db.execute("SELECT body FROM quantity_coverage WHERE store=? AND source=? AND receipt=?", (sid, template, done["receipt"]))]
                self.assertEqual(len(coverage), 1)
                self.assertTrue(coverage[0]["available_collection_complete"])
                self.assertTrue(coverage[0]["available_collection_empty"])
                self.assertFalse(coverage[0]["calendar_complete"])
                self.assertFalse(coverage[0]["zero_confirmed"])
                proof = live.reconcile_wire(self.identity._db, done, self.backend.events, live.quantity_totals(self.identity._db, done))
                self.assertEqual(proof["status"], "MATCH", proof)
                self.assertTrue(proof["available_collection_complete"])


if __name__ == "__main__":
    unittest.main()
