import os
from contextlib import contextmanager
from copy import deepcopy
from importlib.metadata import entry_points
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

PORT = 8417
SERVER = Path(__file__).resolve().parents[1] / "tools" / "serve.py"
CONTEXT = {"tenant_id": "store-one", "profile_id": "profile-a", "profile_version": 1,
           "country": "RU", "currency": "RUB",
           "settings": {"customer-uid": "70111111-2222-4333-8444-555555555551", "sender-counteragent": 12781,
                        "origin-terminal": "181", "origin-locality": "Москва", "arrival-terminal": "271",
                        "arrival-locality": "Тверь", "freight-uid": "0x10101010101010101010101010101010",
                        "volumetric-divisor": 5000},
           "secrets": {"app-key": "10111111-2222-4333-8444-555555555551",
                       "session-id": "40111111-2222-4333-8444-555555555551"}}
ALT_CONTEXT = {**CONTEXT, "tenant_id": "store-two", "profile_id": "profile-b",
               "settings": {**CONTEXT["settings"], "customer-uid": "70111111-2222-4333-8444-555555555552",
                            "sender-counteragent": 12782},
               "secrets": {"app-key": "10111111-2222-4333-8444-555555555552",
                           "session-id": "40111111-2222-4333-8444-555555555552"}}


def adapter():
    (entry,) = entry_points(group="onesell.checkout.shipping.v1", name="dellin")
    assert entry.dist.version == "0.1.0"
    return entry.load()()


def shipping(method="door"):
    address = "Тестовая улица, 4" if method == "door" else None
    return {"method_id": method, "currency": "RUB", "dispatch": {
        "origin": {"locality": "Москва", "warehouse_id": "stock-1"},
        "destination": {"locality": "Тверь", "address": address},
        "parcels": [
            {"parcel_id": "parcel-1", "gross_g": 1300, "outer_mm": {"length": 300, "width": 200, "height": 170},
             "contents": [{"line_id": "sku-a", "quantity": 1}, {"line_id": "sku-b", "quantity": 1}]},
            {"parcel_id": "parcel-2", "gross_g": 650, "outer_mm": {"length": 200, "width": 160, "height": 100},
             "contents": [{"line_id": "sku-a", "quantity": 1}]},
        ]}}


def shipment(base, quote, *ids):
    identity = str(uuid4())
    return {"operation_id": identity, "sender_ref": identity, "order_id": "order-synthetic",
            "method_id": base["method_id"], "dispatch": base["dispatch"], "quote_ref": quote["quote_ref"],
            "parcel_ids": list(ids), "pickup_point_id": quote["points"][0]["id"] if quote["points"] else None,
            "recipient": {"name": "Покупатель Стенда", "phone": "+79990000001",
                          "address": base["dispatch"]["destination"]["address"]},
            "items": {"sku-a": {"title": "Товар А", "unit_price": "400.00", "weight_g": 500},
                      "sku-b": {"title": "Товар Б", "unit_price": "450.50", "weight_g": 600}}}


@contextmanager
def authority(path):
    command = [sys.executable, "-I", str(SERVER), "--db", str(path)]
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
        try:
            for _ in range(50):
                if process.poll() is not None:
                    raise RuntimeError("fixture server failed to start")
                try:
                    with socket.create_connection(("127.0.0.1", PORT), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.02)
            else:
                raise RuntimeError("fixture server did not start")
            yield
        finally:
            process.terminate()
            process.wait(timeout=5)


def mutate(path, statement, params=()):
    with sqlite3.connect(path) as database:
        database.execute(statement, params)


def counts(path):
    with sqlite3.connect(path) as database:
        return dict(database.execute("SELECT kind, calls FROM counts"))


def orders(path):
    with sqlite3.connect(path) as database:
        return database.execute("SELECT request_id, merchant, number, cargo, state FROM orders ORDER BY request_id").fetchall()


class DellinAdapterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "provider.sqlite"
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"ONESELL_DELLIN_REHEARSAL": "1"}).start()

    def set_fault(self, name, value=1):
        mutate(self.path, "INSERT OR REPLACE INTO faults VALUES (?, ?)", (name, value))

    def clear_fault(self):
        mutate(self.path, "DELETE FROM faults")

    def test_profile_is_local_only_and_draft_has_no_mutating_label_or_cancel(self):
        wrapper = adapter()
        self.assertEqual(wrapper.check(CONTEXT), "format_only")
        manifest = wrapper.manifest()
        self.assertEqual(manifest["mode"], "test")
        self.assertEqual([item["id"] for item in manifest["methods"]], ["pickup-point", "door"])
        self.assertTrue({"shipping.label", "shipping.cancel"}.isdisjoint(manifest["capabilities"]))
        with patch.dict(os.environ, {"ONESELL_DELLIN_REHEARSAL": "0"}):
            with self.assertRaisesRegex(ValueError, "shipping_rehearsal_required"):
                wrapper.check(CONTEXT)

    def test_two_parcels_with_exact_total_and_distinct_drafts_after_restart(self):
        wrapper, base = adapter(), shipping()
        with authority(self.path):
            quote = wrapper.quote_shipping(CONTEXT, base)
            self.assertEqual(quote["money"], {"currency": "RUB", "minor_units": 34_550})
            self.assertEqual(quote["eta"], {"min_days": 4, "max_days": 4})
            self.assertEqual([(r["gross_g"], r["volumetric_g"], r["chargeable_g"]) for r in quote["masses"]],
                             [(1300, 2040, 2040), (650, 640, 650)])
            first = shipment(base, quote, "parcel-1")
            second = shipment(base, quote, "parcel-2")
            direct = wrapper.create_shipment(CONTEXT, first)
            self.assertEqual(direct["status"], "pending")
            self.assertNotIn("tracking_number", direct)
            self.set_fault("drop-request")
            self.assertEqual(wrapper.create_shipment(CONTEXT, second), {"status": "unknown", "parcel_ids": ["parcel-2"]})
            self.assertEqual(counts(self.path)["request"], 2)
        with authority(self.path):
            wrapper = adapter()
            self.set_fault("hide-journal")
            self.assertEqual(wrapper.lookup_shipment(CONTEXT, second)["status"], "unknown")
            self.clear_fault()
            recovered = wrapper.lookup_shipment(CONTEXT, second)
            self.assertEqual(recovered["status"], "pending")
            self.assertNotEqual(direct["external_id"], recovered["external_id"])
            self.assertEqual(wrapper.create_shipment(CONTEXT, second), recovered)
            self.assertEqual(counts(self.path)["request"], 2)
            records = orders(self.path)
            self.assertEqual(len(records), 2)
            self.assertEqual([item[-1] for item in records], ["draft", "draft"])

    def test_exact_owner_number_known_id_and_unambiguous_journal_are_required(self):
        wrapper, base = adapter(), shipping()
        with authority(self.path):
            quote = wrapper.quote_shipping(CONTEXT, base)
            first = shipment(base, quote, "parcel-1")
            created = wrapper.create_shipment(CONTEXT, first)
            self.assertEqual(created["status"], "pending")
            for flag in ("omit-customer", "foreign-customer", "wrong-number", "duplicated-journal", "journal-unavailable"):
                with self.subTest(flag=flag):
                    self.set_fault(flag)
                    self.assertEqual(wrapper.lookup_shipment(CONTEXT, first)["status"], "unknown")
                    self.assertEqual(wrapper.create_shipment(CONTEXT, first)["status"], "unknown")
                    self.clear_fault()
            self.assertEqual(wrapper.lookup_shipment(CONTEXT, {**first, "external_id": "invalid"})["status"], "unknown")
            self.assertEqual(wrapper.lookup_shipment(ALT_CONTEXT, {**first, "external_id": created["external_id"]})["status"],
                             "unknown")
            self.assertEqual(counts(self.path)["request"], 1)
            mutate(self.path, "UPDATE orders SET state='inway'")
            recovered = wrapper.lookup_shipment(CONTEXT, first)
            self.assertEqual(recovered["status"], "in_transit")
            self.assertNotEqual(recovered["tracking_number"], recovered["external_id"])
            mutate(self.path, "UPDATE orders SET state='finished'")
            self.assertEqual(wrapper.lookup_shipment(CONTEXT, first)["status"], "delivered")

    def test_confirmed_request_id_must_match_document_before_publish(self):
        wrapper, base = adapter(), shipping()
        with authority(self.path):
            quote = wrapper.quote_shipping(CONTEXT, base)
            first = shipment(base, quote, "parcel-1")
            self.set_fault("wrong-request-id")
            self.assertEqual(wrapper.create_shipment(CONTEXT, first)["status"], "unknown")
            self.assertEqual(wrapper.lookup_shipment(CONTEXT, first)["status"], "pending")
            self.assertEqual(counts(self.path)["request"], 1)

    def test_price_route_and_time_change_block_draft_without_a_write(self):
        wrapper, base = adapter(), shipping()
        with authority(self.path):
            quote = wrapper.quote_shipping(CONTEXT, base)
            first = shipment(base, quote, "parcel-1")
            for flag in ("price-cents", "late-days"):
                with self.subTest(flag=flag):
                    self.set_fault(flag)
                    self.assertEqual(wrapper.create_shipment(CONTEXT, first)["status"], "failed")
                    self.clear_fault()
            bad = deepcopy(first)
            bad["dispatch"]["parcels"][0]["gross_g"] = 1299
            self.assertEqual(wrapper.create_shipment(CONTEXT, bad)["status"], "unknown")
            self.assertEqual(wrapper.create_shipment(CONTEXT, {**first, "pickup_point_id": "271"})["status"], "unknown")
            self.set_fault("contract-price")
            with self.assertRaisesRegex(ValueError, "shipping_tariff_unconfirmed"):
                wrapper.quote_shipping(CONTEXT, base)
            self.assertEqual(len(orders(self.path)), 0)
            self.assertNotIn("request", counts(self.path))

    def test_terminal_together_uses_native_cargo_quantity_and_oversize_fields(self):
        wrapper, base = adapter(), shipping("pickup-point")
        with authority(self.path):
            quote = wrapper.quote_shipping(ALT_CONTEXT, base)
            self.assertEqual(quote["points"], [{"id": "271", "label": "Тестовый терминал",
                                               "address": "Тверь, Тестовый проезд, 1"}])
            self.assertEqual(quote["eta"], {"min_days": 3, "max_days": 3})
            combined = shipment(base, quote, "parcel-1", "parcel-2")
            self.assertEqual(wrapper.create_shipment(ALT_CONTEXT, combined)["status"], "pending")
            self.assertIn('"quantity": 2', orders(self.path)[0][3])
            oversize = shipping()
            oversize["dispatch"]["parcels"] = [
                {"parcel_id": "parcel-1", "gross_g": 50001,
                 "outer_mm": {"length": 3100, "width": 500, "height": 800}, "contents": []}
            ]
            quote = wrapper.quote_shipping(ALT_CONTEXT, oversize)
            self.assertEqual(wrapper.create_shipment(ALT_CONTEXT, shipment(oversize, quote, "parcel-1"))["status"], "pending")
            self.assertIn('"oversizedWeight": 50.001', orders(self.path)[1][3])
            self.assertIn('"oversizedVolume": 1.24', orders(self.path)[1][3])

if __name__ == "__main__":
    unittest.main()
