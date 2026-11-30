"""WB seller returns/movements, from the 2026-11-30 official 12-reports YAML.

Synthetic wire values only. This endpoint does not establish a customer return,
original customer order, provider-guaranteed event ID, or calendar cohort.
The shared runtime owns durable transactions and cross-partition merges.
"""
from copy import deepcopy
import json
import unittest

from platform_core import market_quantity_providers as providers


def context(**changes):
    value = {"provider": "wb", "store": "synthetic-store", "cid": "synthetic-connection",
             "version": 7, "seller": "synthetic-seller", "token_class": "personal",
             "from": "2026-10-01", "to": "2026-10-30", "now": 1795856400}
    value.update(changes)
    return value


def movement(unit=1, **changes):
    value = {"sku": "4600000000001", "brand": "synthetic brand", "completedDt": None,
             "dstOfficeAddress": "synthetic address excluded from projection", "dstOfficeId": 100,
             "expiredDt": "2026-10-20T12:00:00", "kiz": "synthetic\x1dmarking-code",
             "nmId": 101, "orderDt": "2026-10-01", "orderId": 7000 + unit,
             "readyToReturnDt": "2026-10-03T12:00:00", "returnType": "Возврат заблокированного товара",
             "shkId": 8000 + unit, "srid": "synthetic-return-order.r", "returnStatus": "В пути в пвз",
             "stickerId": str(9000 + unit), "subjectName": "synthetic subcategory", "techSize": "0"}
    value.update(changes)
    return value


def response(count=0, rows=None, *, code=200):
    return {"status_code": code, "payload": {"count": count, "report": rows or []}}


def consume(cp=None, *, count=0, rows=None, code=200, ctx=None):
    return providers.consume("WB-06", cp or {}, ctx or context(), response(count, rows, code=code))


class WildberriesSellerMovements(unittest.TestCase):
    def assert_rejected(self, cp, payload, code=None):
        before = deepcopy(cp)
        with self.assertRaises(providers.AdapterError) as caught:
            providers.consume("WB-06", cp, context(), payload)
        if code is not None:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(cp, before, "A failed response must not advance its durable checkpoint")
        return caught.exception

    def test_read_only_request_and_shared_quota_ignore_untrusted_selectors(self):
        ctx = context(status="archive", offset=999, limit=0, url="https://untrusted.invalid")
        request = providers.request("WB-06", {}, ctx)
        self.assertEqual(request["method"], "GET")
        self.assertEqual(request["url"], "https://seller-analytics-api.wildberries.ru/api/analytics/v1/item-returns")
        self.assertEqual(request["params"], {"dateFrom": "2026-10-01", "dateTo": "2026-10-31",
                                           "status": "active", "limit": 1000, "offset": 0})
        self.assertIsNone(request["json"])
        self.assertEqual(request["auth"], "wb")
        self.assertTrue(request["idempotent"])
        self.assertFalse(request["generate"])
        self.assertEqual(request["quota_profile"]["min_interval"], 60)
        base = providers.request("WB-06", {}, context(token_class="base"))
        self.assertEqual(base["quota_profile"]["min_interval"], 1800)
        service = providers.request("WB-06", {}, context(token_class="service", service_id="synthetic-service"))
        self.assertEqual({q["scope"] for q in service["quota_scopes"]}, {"seller", "service"})
        self.assertEqual({q["key"] for q in service["quota_scopes"]}, {"WB-06:list"})

    def test_local_date_window_is_conservatively_covered(self):
        for start, end, api_end in (("2026-10-01", "2026-10-01", "2026-10-02"),
                                    ("2026-01-01", "2026-01-31", "2026-02-01"),
                                    ("2024-02-29", "2024-02-29", "2024-03-01"),
                                    ("1900-01-01", "1900-01-01", "1900-01-02")):
            with self.subTest(start=start, end=end):
                request = providers.request("WB-06", {}, context(**{"from": start, "to": end}))
                self.assertEqual((request["params"]["dateFrom"], request["params"]["dateTo"]), (start, api_end))
        for start, end in (("2026-01-01", "2026-02-01"), ("2026-10-02", "2026-10-01"),
                           ("2026-02-30", "2026-03-01"), ("2026-1-01", "2026-01-02"),
                           ("9999-12-31", "9999-12-31")):
            with self.subTest(start=start, end=end), self.assertRaises(providers.AdapterError):
                providers.request("WB-06", {}, context(**{"from": start, "to": end}))

    def test_active_and_archive_are_both_required(self):
        active = consume(count=1, rows=[movement()])
        self.assertFalse(active["complete"])
        self.assertEqual(active["state"], "collecting")
        self.assertEqual(active["rows"][0]["return_partition"], "active")
        cp = json.loads(json.dumps(active["checkpoint"]))
        request = providers.request("WB-06", cp, context())
        self.assertEqual((request["stage"], request["params"]["status"], request["params"]["offset"]),
                         ("list", "archive", 0))
        archive = consume(cp, count=1, rows=[movement(2, completedDt="2026-10-04 12:00:00")])
        self.assertTrue(archive["complete"])
        self.assertEqual(archive["state"], "ready")
        self.assertEqual(archive["rows"][0]["return_partition"], "archive")
        self.assertEqual(archive["coverage"]["raw_rows"], 2)
        self.assertEqual({name: part["count"] for name, part in archive["coverage"]["partitions"].items()},
                         {"active": 1, "archive": 1})
        self.assertTrue(archive["coverage"]["both_partitions_validated"])
        with self.assertRaises(providers.AdapterError):
            providers.request("WB-06", archive["checkpoint"], context())

    def test_explicit_empty_partitions_do_not_prove_customer_returns(self):
        for first_code, second_code in ((200, 200), (204, 204), (200, 204), (204, 200)):
            with self.subTest(codes=(first_code, second_code)):
                first = consume(code=first_code)
                self.assertFalse(first["complete"])
                self.assertFalse(first["coverage"]["zero_confirmed"])
                last = consume(first["checkpoint"], code=second_code)
                self.assertTrue(last["complete"])
                self.assertEqual(last["state"], "no_data_confirmed")
                self.assertTrue(last["coverage"]["zero_confirmed"])
                self.assertFalse(last["coverage"]["physical_returns_known"])
                self.assertFalse(last["coverage"]["calendar_complete"])
                self.assertFalse(last["coverage"]["cohort_complete"])
                self.assertEqual(last["rows"], [])
                self.assertEqual(last["coverage"]["pages"], 2)

    def test_empty_active_still_collects_nonempty_archive(self):
        active = consume(code=204)
        archive = consume(active["checkpoint"], count=1, rows=[movement()])
        self.assertEqual(archive["state"], "ready")
        self.assertFalse(archive["coverage"]["zero_confirmed"])
        self.assertEqual(archive["coverage"]["partitions"]["active"]["terminal"], "http_204")

    def test_short_page_resumes_offset_until_count_is_exhausted(self):
        first = consume(count=3, rows=[movement(1)])
        saved = json.loads(json.dumps(first["checkpoint"]))
        self.assertEqual(saved["return_partition"], "active")
        self.assertEqual((saved["offset"], saved["total"]), (1, 3))
        request = providers.request("WB-06", saved, context())
        self.assertEqual(request["params"]["offset"], 1)
        self.assertEqual(request["params"]["status"], "active")
        second = consume(saved, count=3, rows=[movement(2), movement(3)])
        self.assertEqual(second["checkpoint"]["return_partition"], "archive")
        self.assertNotIn("total", second["checkpoint"])
        self.assertEqual(second["checkpoint"]["completed_partitions"]["active"],
                         {"count": 3, "rows": 3, "pages": 2, "terminal": "count"})
        archive = consume(second["checkpoint"], count=2, rows=[movement(4)])
        saved = json.loads(json.dumps(archive["checkpoint"]))
        self.assertEqual(providers.request("WB-06", saved, context())["params"]["offset"], 1)
        last = consume(saved, count=2, rows=[movement(5)])
        self.assertTrue(last["complete"])
        self.assertEqual(last["coverage"]["raw_rows"], 5)
        self.assertEqual(last["coverage"]["pages"], 4)

    def test_checkpoint_is_bound_to_store_generation_and_requested_window(self):
        saved = consume(count=2, rows=[movement()])["checkpoint"]
        for changes in ({"store": "other-store"}, {"seller": "other-seller"}, {"cid": "other-key"},
                        {"version": 8}, {"from": "2026-10-02"}, {"to": "2026-10-29"}):
            with self.subTest(changes=changes), self.assertRaises(providers.AdapterError) as caught:
                providers.request("WB-06", saved, context(**changes))
            self.assertEqual(caught.exception.code, "QUANTITY_SCOPE_CHANGED")

    def test_invalid_checkpoint_cannot_skip_partition_or_offset(self):
        saved = consume(count=3, rows=[movement()])["checkpoint"]
        for changes in ({"return_partition": "unknown"}, {"return_partition": "archive"},
                        {"offset": -1}, {"offset": True}, {"offset": 1.0}, {"offset": 2},
                        {"total": 1}, {"total": "3"}, {"partition_pages": 0}):
            with self.subTest(changes=changes), self.assertRaises(providers.AdapterError):
                providers.request("WB-06", dict(saved, **changes), context())
        with self.assertRaises(providers.AdapterError):
            providers.request("WB-06", {"return_partition": "archive"}, context())

    def test_count_is_required_nonnegative_wire_integer(self):
        for value in (-1, True, False, 1.0, "1", "0", None, [], {}):
            with self.subTest(count=value):
                self.assert_rejected({}, response(value), "QUANTITY_RETURN_COUNT")
        self.assert_rejected({}, {"status_code": 200, "payload": {"report": []}}, "QUANTITY_RETURN_COUNT")

    def test_changing_count_missing_page_and_premature_204_fail_closed(self):
        saved = consume(count=3, rows=[movement()])["checkpoint"]
        self.assert_rejected(saved, response(4, [movement(2)]), "QUANTITY_TOTAL_CHANGED")
        self.assert_rejected(saved, response(3, []), "QUANTITY_RETURN_INCOMPLETE")
        self.assert_rejected(saved, response(code=204), "QUANTITY_RETURN_INCOMPLETE")
        self.assert_rejected({}, response(0, [movement()]), "QUANTITY_RETURN_INCOMPLETE")
        self.assert_rejected({}, response(1, [movement(), movement(2)]), "QUANTITY_RETURN_INCOMPLETE")
        self.assert_rejected({}, response(2, []), "QUANTITY_RETURN_INCOMPLETE")

    def test_page_limit_and_explicit_total_handle_exactly_one_thousand_items(self):
        batch = [movement(unit) for unit in range(1, 1001)]
        first = consume(count=1000, rows=batch)
        self.assertEqual(first["checkpoint"]["return_partition"], "archive")
        self.assertEqual(first["checkpoint"]["completed_partitions"]["active"]["count"], 1000)
        self.assert_rejected({}, response(1001, batch + [movement(1001)]), "QUANTITY_RETURN_SCHEMA")

    def test_duplicate_rows_and_repeated_pages_fail_closed(self):
        self.assert_rejected({}, response(2, [movement(), movement()]), "QUANTITY_DUPLICATE_ROW")
        saved = consume(count=4, rows=[movement(1), movement(2)])["checkpoint"]
        self.assert_rejected(saved, response(4, [movement(1), movement(2)]), "QUANTITY_DUPLICATE_PAGE")
        # A changed SKU does not turn the same candidate unit/order into an
        # independently countable movement; runtime also checks across pages.
        self.assert_rejected({}, response(2, [movement(), movement(nmId=102)]), "QUANTITY_DUPLICATE_ROW")

    def test_candidate_identity_is_stable_across_status_and_partition(self):
        first = consume(count=1, rows=[movement()])
        changed = movement(returnStatus="Получен продавцом", completedDt="2026-10-04T12:00:00")
        last = consume(first["checkpoint"], count=1, rows=[changed])
        a, b = first["rows"][0], last["rows"][0]
        self.assertEqual(a["natural_key"], b["natural_key"])
        self.assertNotEqual(a["return_partition"], b["return_partition"])
        self.assertNotEqual(a["return_status"], b["return_status"])
        # Raw page receipts and eventual unique local rows are different counts.
        self.assertEqual(last["coverage"]["raw_rows"], 2)
        self.assertEqual(len({a["natural_key"], b["natural_key"]}), 1)
        self.assertEqual(a["identity_basis"], "return_order_and_unit_candidate")

    def test_same_sku_distinct_units_and_distinct_return_orders_do_not_collapse(self):
        cases = [movement(1), movement(2), movement(1, srid="synthetic-return-order"),
                 movement(1, srid="second-return-order.r")]
        result = consume(count=4, rows=cases)
        self.assertEqual(len({row["natural_key"] for row in result["rows"]}), 4)
        self.assertEqual({row["sku"] for row in result["rows"]}, {"101"})
        self.assertEqual(sum(row["movement_qty"] for row in result["rows"]), 4)
        for row in result["rows"]:
            self.assertNotIn("order_id", row)
            self.assertNotIn("ordered_at", row)
            self.assertFalse(row["original_order_known"])

    def test_unresolved_identity_cannot_publish_fabricated_unique_units(self):
        for changes in ({"nmId": 0}, {"nmId": -1}, {"shkId": 0}, {"shkId": -1},
                        {"srid": ""}, {"srid": " "}, {"srid": "0"}):
            with self.subTest(changes=changes):
                self.assert_rejected({}, response(1, [movement(**changes)]), "QUANTITY_RETURN_IDENTITY_UNRESOLVED")

    def test_missing_auxiliary_identifiers_remain_unknown_without_losing_primary_identity(self):
        for placeholder in ("", "0", " "):
            with self.subTest(placeholder=placeholder):
                first=consume(count=1,rows=[movement(orderId=0,stickerId=placeholder,sku=placeholder)])
                row=first["rows"][0]
                self.assertTrue(row["identity_complete"])
                self.assertEqual((row["sku"],row["unit_id"],row["return_order_id"]),
                    ("101","8001","synthetic-return-order.r"))
                for name in ("return_assembly_id","return_sticker_id","item_barcode"):
                    self.assertIsNone(row[name])
                self.assertFalse(row["physical_returns_known"])
                self.assertIsNone(row["physical_return_qty"])
                last=consume(first["checkpoint"],count=1,rows=[movement(completedDt="2026-10-04T12:00:00")])
                self.assertTrue(last["complete"])
                self.assertEqual(row["natural_key"],last["rows"][0]["natural_key"])
                self.assertEqual(last["rows"][0]["return_assembly_id"],"7001")

    def test_required_wire_fields_and_types_are_validated(self):
        original = movement()
        for field in original:
            value = deepcopy(original)
            del value[field]
            with self.subTest(missing=field):
                self.assert_rejected({}, response(1, [value]), "QUANTITY_RETURN_SCHEMA")
        for field, value in (("shkId", "8001"), ("nmId", True), ("orderId", 1.0), ("dstOfficeId", None),
                             ("brand", None), ("dstOfficeAddress", {}), ("sku", 4600000000001),
                             ("kiz", 123), ("completedDt", False), ("returnReason", None)):
            with self.subTest(field=field):
                self.assert_rejected({}, response(1, [movement(**{field: value})]), "QUANTITY_RETURN_SCHEMA")

    def test_projection_drops_address_labeling_finances_and_unneeded_strings(self):
        wire = movement(returnReason="synthetic private reason", buyer={"name": "synthetic buyer"},
                        amount=987654321, authorization="synthetic credential")
        result = consume(count=1, rows=[wire])
        row = result["rows"][0]
        for field in ("dstOfficeAddress", "dstOfficeId", "brand", "kiz", "returnReason", "subjectName",
                      "techSize", "buyer", "amount", "authorization"):
            self.assertNotIn(field, row)
        encoded = json.dumps(result, ensure_ascii=False)
        for text in ("synthetic address", "synthetic brand", "marking-code", "synthetic private reason",
                     "synthetic buyer", "987654321", "synthetic credential"):
            self.assertNotIn(text, encoded)
        self.assertEqual(row["item_barcode"], wire["sku"])
        self.assertEqual(row["unit_id"], str(wire["shkId"]))
        self.assertEqual(row["return_assembly_id"], str(wire["orderId"]))
        self.assertEqual(row["return_sticker_id"], wire["stickerId"])

    def test_unknown_nonempty_types_statuses_and_optional_reason_remain_observations(self):
        for kind in ("Возврат неопознанного товара", "Перемещение между складами", "Возврат брака", "Future movement kind"):
            wire = movement(returnType=kind, returnStatus="Future provider status")
            with self.subTest(kind=kind):
                row = consume(count=1, rows=[wire])["rows"][0]
                self.assertEqual(row["return_type"], kind)
                self.assertEqual(row["return_status"], "Future provider status")
                self.assertEqual(row["quantity_basis"], "seller_return_movement")
                self.assertEqual(row["customer_return_classification"], "unknown")
                self.assertIsNone(row["physical_return_qty"])
                self.assertFalse(row["physical_returns_known"])
                self.assertTrue(row["complete"])
        for changes in ({"returnType": ""}, {"returnStatus": "   "}):
            self.assert_rejected({}, response(1, [movement(**changes)]), "QUANTITY_RETURN_CLASSIFICATION_UNRESOLVED")

    def test_archive_and_seller_receipt_do_not_become_customer_returns(self):
        cp = consume(code=204)["checkpoint"]
        row = consume(cp, count=1, rows=[movement(completedDt="2026-10-05T10:00:00",
            returnStatus="Получен продавцом")])["rows"][0]
        self.assertTrue(row["seller_receipt_reported"])
        self.assertEqual(row["return_partition"], "archive")
        self.assertFalse(row["terminal"])
        self.assertFalse(row["original_order_known"])
        self.assertFalse(row["physical_returns_known"])
        for field in ("ordered_qty", "delivered_qty", "cancelled_qty", "physical_return_qty", "lost_qty"):
            self.assertIsNone(row[field])

    def test_timestamp_strings_keep_their_original_timezone_information(self):
        for received in ("2026-10-05T10:20:30", "2026-10-05 10:20:30", "2026-10-05T10:20:30+03:00",
                         "2026-10-05T10:20:30Z"):
            with self.subTest(received=received):
                row = consume(count=1, rows=[movement(completedDt=received)])["rows"][0]
                self.assertEqual(row["seller_received_at"], received)
                self.assertEqual(row["ready_for_seller_at"], "2026-10-03T12:00:00")
                self.assertEqual(row["return_requested_at"], "2026-10-01")
        row = consume(count=1, rows=[movement(readyToReturnDt=None, expiredDt=None)])["rows"][0]
        self.assertIsNone(row["seller_received_at"])
        self.assertIsNone(row["ready_for_seller_at"])
        self.assertIsNone(row["storage_expires_at"])

    def test_invalid_dates_and_inconsistent_receipt_chronology_fail_closed(self):
        for changes in ({"orderDt": "2026-02-30"}, {"orderDt": "2026-10-01T00:00:00"},
                        {"completedDt": "not-a-date"}, {"readyToReturnDt": "2026-10-03"},
                        {"expiredDt": "2026-02-30T12:00:00"}):
            with self.subTest(changes=changes):
                self.assert_rejected({}, response(1, [movement(**changes)]), "QUANTITY_DATE")
        for changes in ({"completedDt": "2026-09-01T12:00:00"}, {"readyToReturnDt": "2026-09-01T12:00:00"},
                        {"expiredDt": "2026-09-01T12:00:00"}, {"completedDt": "2026-10-02T12:00:00"},
                        {"expiredDt": "2026-10-02T12:00:00"}):
            with self.subTest(changes=changes):
                self.assert_rejected({}, response(1, [movement(**changes)]), "QUANTITY_RETURN_DATES_INCONSISTENT")

    def test_reporting_selectors_do_not_assert_filtering_by_return_order_date(self):
        wire = movement(orderDt="2026-07-01", readyToReturnDt=None, expiredDt=None)
        first = consume(count=1, rows=[wire])
        result = consume(first["checkpoint"], code=204)
        self.assertEqual(first["rows"][0]["return_requested_at"], "2026-07-01")
        coverage = result["coverage"]
        self.assertEqual((coverage["from"], coverage["to"]), ("2026-10-01", "2026-10-30"))
        self.assertEqual((coverage["api_date_from"], coverage["api_date_to"]), ("2026-10-01", "2026-10-31"))
        self.assertEqual(coverage["date_axis"], "provider_reporting_period_unspecified")
        self.assertEqual(coverage["snapshot_consistency"], "not_documented")
        self.assertFalse(coverage["calendar_complete"])
        self.assertFalse(coverage["cohort_complete"])

    def test_http_domain_and_schema_errors_never_echo_response_or_advance(self):
        saved = consume(count=2, rows=[movement()])["checkpoint"]
        responses = [{"status_code": code, "payload": {"detail": "private-provider-text"}}
                     for code in (201, 400, 401, 402, 403, 408, 429, 500, 503)]
        responses += [{"status_code": 200, "payload": {"error": "private-provider-text"}},
                      {"status_code": 200, "content": b'{"private-provider-text":'},
                      {"status_code": 200, "payload": {"count": 2, "report": {}}}]
        for payload in responses:
            with self.subTest(status=payload["status_code"]):
                error = self.assert_rejected(saved, payload)
                self.assertNotIn("private-provider-text", str(error))


if __name__ == "__main__":
    unittest.main()
