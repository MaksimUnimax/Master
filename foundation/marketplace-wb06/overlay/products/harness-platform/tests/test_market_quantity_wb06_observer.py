"""Independent WB-06 wire evidence and real loopback HTTP; no live seller data."""
from copy import deepcopy
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from acceptance import market_quantity_live as live
from platform_core import market_quantity as q
from platform_core import market_quantity_providers as providers
from tests import test_market_quantity_runtime as runtime_tests
from tests.fixtures import market_quantity_cases as fixtures


def request(partition="active", offset=0, **params):
    return {"method": "GET", "url": "https://seller-analytics-api.wildberries.ru/api/analytics/v1/item-returns",
            "stage": "list", "json": None, "generate": False, "download": False,
            "params": {"dateFrom": "2026-10-01", "dateTo": "2026-10-31", "status": partition,
                       "offset": offset, "limit": 1000, **params}}


def observation(rows, *, partition="active", offset=0, total=None, status=200):
    response = {"status_code": status, "payload": {"count": len(rows) if total is None else total, "report": rows}}
    return live.wire_quantities("WB-06", request(partition, offset), response, fixtures.context_for("WB-06"))


def local_fingerprints(pages):
    # This helper tests only cross-page evidence aggregation. The real runtime
    # test below independently compares these wire hashes with persisted rows.
    rows = {}
    for page in pages:
        for row in page["movement_page"]["rows"]:
            rows[row["key_sha256"]] = deepcopy(row)
    return {"rows": list(rows.values()), "movement_qty": len(rows)}


class WB06WireObserver(unittest.TestCase):
    def test_wire_observer_is_independent_and_never_emits_private_values(self):
        row = fixtures.wb_seller_movement(returnType="Будущий тип перемещения", returnStatus="Будущий статус")
        raw = {"status_code": 200, "payload": {"count": 1, "report": [row]}}
        before = deepcopy(raw)
        with patch.object(providers, "consume", side_effect=AssertionError("observer used product parser")), \
             patch.object(providers, "request", side_effect=AssertionError("observer used request generator")):
            result = live.wire_quantities("WB-06", request(), raw, fixtures.context_for("WB-06"))
        self.assertEqual(result["status"], "OBSERVED")
        self.assertEqual(result["metrics"], {"seller_return_movement.rows": 1, "seller_return_movement.movement_qty": 1})
        key = sha256(json.dumps(["synthetic-return-order-1", "8001"], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(result["movement_page"]["rows"][0]["key_sha256"], key)
        encoded = json.dumps(result, ensure_ascii=False)
        for private in ("synthetic-return-order-1", "synthetic-barcode-1", "synthetic-sticker-1", "buyer-data-must-not-survive",
                        "999999", "Будущий тип перемещения", "Будущий статус"):
            self.assertNotIn(private, encoded)
        self.assertEqual(raw, before)

    def test_strict_count_query_and_required_wire_schema(self):
        row = fixtures.wb_seller_movement()
        valid = {"status_code": 200, "payload": {"count": 1, "report": [row]}}
        replies = []
        for count in (True, -1, "1", None, 0):
            replies.append({"status_code": 200, "payload": {"count": count, "report": [row]}})
        replies.extend(({"status_code": 200, "payload": {"count": 1, "report": []}},
                        {"status_code": 200, "payload": {"count": 0}},
                        {"status_code": 200, "payload": {"count": 1, "report": {}}}))
        for missing in ("sku", "completedDt", "orderDt", "returnStatus", "shkId", "stickerId"):
            bad = deepcopy(row); bad.pop(missing)
            replies.append({"status_code": 200, "payload": {"count": 1, "report": [bad]}})
        for index, response in enumerate(replies):
            with self.subTest(response=index):
                self.assertEqual(live.wb06_wire_quantities(request(), response), {"status": "UNSUPPORTED_WIRE_SCHEMA", "metrics": {}})
        malformed = [request(status="unknown"), request(offset=-1), request(offset=True), request(limit=1001),
                     request(limit=0), request(dateTo="2026-10-01"), request(dateTo="2026-11-02"),
                     request(dateFrom="20261001")]
        for field, value in (("method", "POST"), ("stage", "download"), ("url", "https://example.invalid/api/analytics/v1/item-returns"),
                             ("json", {})):
            bad = request(); bad[field] = value; malformed.append(bad)
        for index, spec in enumerate(malformed):
            with self.subTest(request=index):
                self.assertEqual(live.wb06_wire_quantities(spec, valid)["status"], "UNSUPPORTED_WIRE_SCHEMA")

    def test_unknown_identity_and_inconsistent_timestamps_do_not_certify_zero(self):
        for field, value in (("nmId", 0), ("shkId", 0), ("srid", ""), ("srid", "0")):
            with self.subTest(identity=field):
                result = observation([fixtures.wb_seller_movement(**{field: value})])
                self.assertEqual(result, {"status": "UNRESOLVED_WIRE_IDENTITY", "metrics": {}})
        for changes in ({"returnStatus": " "}, {"returnType": ""}):
            self.assertEqual(observation([fixtures.wb_seller_movement(**changes)])["status"], "UNRESOLVED_WIRE_CLASSIFICATION")
        for changes in ({"completedDt": "2026-09-30T12:00:00"},
                        {"readyToReturnDt": "2026-10-01T14:00:00", "completedDt": "2026-10-01T13:59:59"},
                        {"readyToReturnDt": "2026-10-01T14:00:00+03:00", "expiredDt": "2026-10-01T09:00:00Z"}):
            self.assertEqual(observation([fixtures.wb_seller_movement(**changes)])["status"], "INCONSISTENT_WIRE_DATES")

    def test_unknown_auxiliary_identifiers_preserve_primary_identity_and_do_not_make_pairs(self):
        complete = observation([fixtures.wb_seller_movement()])["movement_page"]["rows"][0]
        for assembly in (0, -1):
            observed = observation([fixtures.wb_seller_movement(orderId=assembly, stickerId=" ", sku="0")])
            self.assertEqual(observed["status"], "OBSERVED")
            row = observed["movement_page"]["rows"][0]
            self.assertEqual(row["key_sha256"], complete["key_sha256"])
            self.assertEqual(row["stable_sha256"], complete["stable_sha256"])
            self.assertEqual(row["auxiliary_sha256"], {field: None for field in live.WB06_AUXILIARY_FIELDS})

    def test_no_date_filter_axis_or_timezone_is_invented(self):
        # orderDt is not documented as the endpoint filter axis. A legitimate
        # row must not be dropped merely because its return order predates it.
        row = fixtures.wb_seller_movement(day="2025-12-01", completedDt="2025-12-02 11:00:00",
                                          readyToReturnDt="2025-12-02T09:00:00+03:00")
        self.assertEqual(observation([row])["status"], "OBSERVED")
        changed = deepcopy(row); changed["completedDt"] += "+00:00"
        a = observation([row])["movement_page"]["rows"][0]
        b = observation([changed])["movement_page"]["rows"][0]
        self.assertEqual(a["stable_sha256"], b["stable_sha256"])
        self.assertNotEqual(a["projection_sha256"], b["projection_sha256"])

    def test_paginated_active_archive_overlap_conserves_unique_movements(self):
        pages = [observation([fixtures.wb_seller_movement(1)], total=2),
                 observation([fixtures.wb_seller_movement(2)], offset=1, total=2),
                 observation([fixtures.wb_seller_movement(1, "archive")], partition="archive", total=2),
                 observation([fixtures.wb_seller_movement(3, "archive")], partition="archive", offset=1, total=2)]
        result = live.reconcile_wb06_observations(pages, local_fingerprints(pages))
        self.assertEqual(result["status"], "MATCH")
        self.assertEqual((result["raw_rows"], result["unique_rows"]), (4, 3))
        self.assertEqual(result["comparisons"]["seller_return_movement.movement_qty"], {"api": 3, "local": 3, "equal": True})
        self.assertFalse(result["calendar_complete"])
        self.assertFalse(result["physical_returns_known"])
        local = local_fingerprints(pages); local["rows"][0]["projection_sha256"] = "0"*64
        self.assertIn("safe_projection_mismatch", live.reconcile_wb06_observations(pages, local)["problems"])

    def test_duplicate_conflict_gap_count_change_and_unfinished_partition_fail(self):
        active = observation([fixtures.wb_seller_movement(1)])
        archived = observation([fixtures.wb_seller_movement(2, "archive")], partition="archive")
        cases = []
        duplicate = observation([fixtures.wb_seller_movement(1), fixtures.wb_seller_movement(1)])
        cases.append(([duplicate, archived], "duplicate_within_partition"))
        conflict = observation([fixtures.wb_seller_movement(1, "archive", nmId=102)], partition="archive")
        cases.append(([active, conflict], "conflicting_movement_identity"))
        auxiliary_conflict = observation([fixtures.wb_seller_movement(1, "archive", orderId=7999)], partition="archive")
        cases.append(([active, auxiliary_conflict], "conflicting_movement_auxiliary_identity"))
        start = observation([fixtures.wb_seller_movement(1)], total=2)
        gap = observation([fixtures.wb_seller_movement(2)], offset=2, total=3)
        cases.append(([start, gap, archived], "noncontiguous_offset"))
        changed = observation([fixtures.wb_seller_movement(2)], offset=1, total=3)
        cases.append(([start, changed, archived], "count_changed"))
        cases.append(([start, archived], "incomplete_partitions"))
        cases.append(([active], "incomplete_partitions"))
        cases.append(([archived, active], "partition_order"))
        for pages, problem in cases:
            with self.subTest(problem=problem):
                result = live.reconcile_wb06_observations(pages, local_fingerprints(pages))
                self.assertEqual(result["status"], "MISMATCH")
                self.assertIn(problem, result["problems"])

    def test_empty_requires_both_partitions_and_preserves_204_contract(self):
        pages = [observation([], status=204), observation([], partition="archive")]
        self.assertEqual(live.reconcile_wb06_observations(pages, local_fingerprints(pages))["status"], "MATCH")
        self.assertEqual(live.reconcile_wb06_observations(pages[:1], local_fingerprints(pages))["status"], "MISMATCH")
        self.assertEqual(observation([], offset=1, status=204)["status"], "UNSUPPORTED_WIRE_SCHEMA")
        bad = observation([fixtures.wb_seller_movement(srid="")])
        self.assertEqual(live.reconcile_wb06_observations([bad], {"rows": [], "movement_qty": 0})["status"], "UNRESOLVED_WIRE_IDENTITY")


class WB06HTTPObserver(unittest.IsolatedAsyncioTestCase):
    # Reuse only lifecycle helpers; do not duplicate inherited test scenarios.
    create = runtime_tests.Runtime.create
    job = runtime_tests.Runtime.job
    step = runtime_tests.Runtime.step
    finish = runtime_tests.Runtime.finish
    asyncTearDown = runtime_tests.Runtime.asyncTearDown

    async def asyncSetUp(self):
        await runtime_tests.Runtime.asyncSetUp(self)
        self.backend = live.EvidenceBackend(self.state, self.root/"wire.jsonl", run_id="wb06-synthetic")
        self.backend.clock = self.clock
        self.backend.jitter = 0

    async def test_actual_get_pagination_and_unique_persisted_projection(self):
        rows = {"active": [fixtures.wb_seller_movement(1), fixtures.wb_seller_movement(2)],
                "archive": [fixtures.wb_seller_movement(1, "archive"), fixtures.wb_seller_movement(3, "archive")]}
        jid, _, sid = self.create("WB-06", context={"wb06_rows": rows, "wb06_page_size": 1})
        done = await self.finish(jid)
        self.assertEqual(done["state"], "ready", done)
        self.assertEqual([(e["return_partition"], e["offset"]) for e in self.lab.events],
                         [("active", 0), ("active", 1), ("archive", 0), ("archive", 1)])
        self.assertTrue(all(e["method"] == "GET" and e["path"] == "/api/analytics/v1/item-returns" for e in self.lab.events))
        self.assertEqual(self.lab.errors, [])
        totals = live.quantity_totals(self.identity._db, done)
        reconciliation = live.reconcile_wire(self.identity._db, done, self.backend.events, totals)
        self.assertEqual(reconciliation["status"], "MATCH", reconciliation)
        self.assertEqual((reconciliation["raw_rows"], reconciliation["unique_rows"]), (4, 3))
        with q.local(self.identity._db, self.ws, "wb") as db:
            persisted = [json.loads(row[0]) for row in db.execute("SELECT body FROM quantity_rows WHERE store=? AND source='WB-06'", (sid,))]
        self.assertEqual(len(persisted), 3)
        self.assertTrue(all(row["movement_qty"] == 1 and row["physical_return_qty"] is None and not row["physical_returns_known"] for row in persisted))
        self.assertEqual(next(row for row in persisted if row["return_order_id"] == "synthetic-return-order-1")["return_partition"], "archive")
        serialized = json.dumps(totals)+self.backend.path.read_text()
        for private in ("synthetic-return-order-1", "synthetic-barcode-1", "synthetic-sticker-1", "buyer-data-must-not-survive", "999999"):
            self.assertNotIn(private, serialized)
        # A different job's coincident epoch/step cannot replace evidence.
        foreign = deepcopy(self.backend.events); foreign[0]["job"] = "unrelated-job"
        self.assertEqual(live.reconcile_wire(self.identity._db, done, foreign, totals)["status"], "NOT_FULLY_OBSERVED_THIS_RUN")

    async def test_transport_query_mutation_is_detected(self):
        spec = request()
        self.lab.prepare("WB-06", spec, fixtures.context_for("WB-06"), self.clock)
        await self.client.get(spec["url"], params={**spec["params"], "status": "archive"})
        self.assertIn("unexpected request query", self.lab.errors)
        self.assertEqual(self.lab.events[0]["return_partition"], "archive")

    async def test_archive_enrichment_and_missing_auxiliary_values_match_retained_projection(self):
        # Independent observations must predict both newly supplied auxiliary
        # IDs and preservation of IDs missing in a later archived response.
        rows = {"active": [fixtures.wb_seller_movement(1, orderId=0, stickerId="", sku="0"),
                           fixtures.wb_seller_movement(2)],
                "archive": [fixtures.wb_seller_movement(1, "archive"),
                            fixtures.wb_seller_movement(2, "archive", orderId=0, stickerId="0", sku="")]}
        jid, _, sid = self.create("WB-06", context={"wb06_rows": rows, "wb06_page_size": 1})
        done = await self.finish(jid)
        self.assertEqual(done["state"], "ready", done)
        totals = live.quantity_totals(self.identity._db, done)
        result = live.reconcile_wire(self.identity._db, done, self.backend.events, totals)
        self.assertEqual(result["status"], "MATCH", result)
        self.assertEqual((result["raw_rows"], result["unique_rows"]), (4, 2))
        with q.local(self.identity._db, self.ws, "wb") as db:
            persisted = [json.loads(row[0]) for row in db.execute("SELECT body FROM quantity_rows WHERE store=? AND source='WB-06'", (sid,))]
        self.assertEqual(len(persisted), 2)
        for n in (1, 2):
            row = next(item for item in persisted if item["return_order_id"] == "synthetic-return-order-"+str(n))
            self.assertEqual(row["return_assembly_id"], str(7000+n))
            self.assertEqual(row["return_sticker_id"], "synthetic-sticker-"+str(n))
            self.assertEqual(row["item_barcode"], "synthetic-barcode-"+str(n))
            self.assertEqual(row["return_partition"], "archive")
        altered = deepcopy(totals)
        altered["movement_observation"]["rows"][0]["auxiliary_sha256"]["return_assembly_id"] = None
        self.assertIn("safe_projection_mismatch", live.reconcile_wire(self.identity._db, done, self.backend.events, altered)["problems"])


if __name__ == "__main__":
    unittest.main()
