"""Loopback Delovye Linii wire fixture with persistent synthetic shipments."""

import argparse
from datetime import date, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
import sqlite3

PORT = 8417
PROFILES = {
    "40111111-2222-4333-8444-555555555551": {
        "appkey": "10111111-2222-4333-8444-555555555551",
        "uid": "70111111-2222-4333-8444-555555555551", "counteragent": 12781, "contact": 13181, "phone": 13481,
    },
    "40111111-2222-4333-8444-555555555552": {
        "appkey": "10111111-2222-4333-8444-555555555552",
        "uid": "70111111-2222-4333-8444-555555555552", "counteragent": 12782, "contact": 13182, "phone": 13482,
    },
}


def require(condition):
    if not condition:
        raise ValueError("fixture request fields")


def connect(path):
    session = sqlite3.connect(path)
    session.row_factory = sqlite3.Row
    return session


def initialize(path):
    with connect(path) as session:
        session.executescript("""
            CREATE TABLE IF NOT EXISTS orders (
                request_id INTEGER PRIMARY KEY AUTOINCREMENT, merchant TEXT NOT NULL, number TEXT NOT NULL,
                address INTEGER NOT NULL, cargo TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'draft',
                UNIQUE(merchant, number)
            );
            CREATE TABLE IF NOT EXISTS faults (kind TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE IF NOT EXISTS counts (kind TEXT PRIMARY KEY, calls INTEGER NOT NULL);
        """)


def setting(db, key):
    row = db.execute("SELECT value FROM faults WHERE kind=?", (key,)).fetchone()
    return row[0] if row else 0


def ok(body):
    return 200, {"metadata": {"status": 200}, **body}


def error(code, transport=400):
    return transport, {"metadata": {"status": transport}, "errors": [{"code": code}]}


def verify_route(delivery):
    require(set(delivery) == {"deliveryType", "derival", "arrival"})
    require(delivery["deliveryType"] == {"type": "auto"})
    source, target = delivery["derival"], delivery["arrival"]
    require(set(source) == {"variant", "terminalID", "produceDate"})
    require(source["variant"] == "terminal" and source["terminalID"] == "181")
    planned = date.fromisoformat(source["produceDate"])
    if target.get("variant") == "address":
        require(set(target) == {"variant", "address"} and set(target["address"]) == {"search"})
        require(target["address"]["search"] == "Тверь, Тестовая улица, 4")
    else:
        require(target == {"variant": "terminal", "terminalID": "271"})
    return planned, target["variant"]


def verify_cargo(cargo):
    required_fields = {"quantity", "length", "width", "height", "weight", "totalWeight", "totalVolume",
                       "hazardClass", "freightUID"}
    optional_fields = {"oversizedWeight", "oversizedVolume"}
    require(set(cargo) in (required_fields, required_fields | optional_fields))
    require(cargo["hazardClass"] == 0 and cargo["freightUID"] == "0x10101010101010101010101010101010")
    weights = (Decimal(str(cargo["weight"])), Decimal(str(cargo["totalWeight"])))
    require(Decimal(0) < weights[0] <= weights[1])
    require(type(cargo["quantity"]) is int and cargo["quantity"] > 0)
    require(min(cargo["length"], cargo["width"], cargo["height"], cargo["totalVolume"]) > 0)
    oversized = cargo["length"] > 3 or cargo["width"] > 2 or cargo["height"] > 2 or cargo["weight"] > 50
    require((optional_fields <= set(cargo)) is oversized)
    return weights[1]


def thresholds(db, profile, body):
    require(set(body) == {"serviceKind", "periodFrom"} and body["serviceKind"] == "auto")
    require(body["periodFrom"].endswith("T00:00:00"))
    date.fromisoformat(body["periodFrom"][:10])
    return ok({"data": [{"serviceKind": "auto", "oversizedLength": 3, "oversizedWidth": 2,
                         "oversizedHeight": 2, "oversizedWeight": 50, "oversizedVolume": 3}]})


def calculator(db, profile, body):
    require(set(body) == {"delivery", "members", "cargo", "payment"})
    require(body["members"] == {"requester": {"role": "sender", "uid": profile["uid"]}})
    require(body["payment"] == {"type": "noncash", "paymentCitySearch": {"search": "Москва"}})
    planned, variant = verify_route(body["delivery"])
    weight = verify_cargo(body["cargo"])
    fee = {Decimal("1.3"): Decimal("200.00"), Decimal("0.65"): Decimal("145.50"),
           Decimal("1.95"): Decimal("345.50")}.get(weight, Decimal("4567.89"))
    fee += Decimal(setting(db, "price-cents")) / 100
    if body["cargo"]["quantity"] > 1:
        fee += Decimal(setting(db, "group-price-cents")) / 100
    ready = planned + timedelta(days=2 + setting(db, "late-days"))
    answer = {
        "derival": {"price": "0", "contractPrice": False},
        "intercity": {"price": str(fee), "contractPrice": bool(setting(db, "contract-price"))},
        "arrival": {"price": "0", "contractPrice": False},
        "price": str(fee),
        "orderDates": {"giveoutFromOspReceiver": ready.isoformat() + " 12:00:00",
                       "giveoutFromOspReceiverMax": ready.isoformat() + " 18:00:00"},
    }
    if variant == "address":
        answer["deliveryTerm"] = 1
    else:
        answer["arrival"]["terminals"] = [{"id": "271", "name": "Тестовый терминал",
                                            "address": "Тверь, Тестовый проезд, 1", "price": "0",
                                            "contractPrice": False}]
    return ok({"data": answer})


def request(db, profile, body):
    require(set(body) == {"inOrder", "delivery", "cargo", "members", "payment"})
    require(body["inOrder"] is False)
    _, variant = verify_route(body["delivery"])
    verify_cargo(body["cargo"])
    members = body["members"]
    require(set(members) == {"requester", "sender", "receiver"})
    require(members["requester"] == {"role": "sender", "uid": profile["uid"]})
    require(members["sender"] == {"counteragentID": profile["counteragent"],
                                  "contactIDs": [profile["contact"]], "phoneIDs": [profile["phone"]]})
    require(set(members["receiver"]) == {"counteragent"})
    receiver = members["receiver"]["counteragent"]
    require(set(receiver) == {"form", "isAnonym", "phone", "name"})
    require(receiver["form"] == "0xAB91FEEA04F6D4AD48DF42161B6C2E7A" and receiver["isAnonym"] is True)
    require(re.fullmatch(r"7[0-9]{10}", receiver["phone"]) and isinstance(receiver["name"], str))
    payment = body["payment"]
    require(set(payment) == {"type", "primaryPayer", "cashOnDelivery"} and payment["type"] == "noncash"
            and payment["primaryPayer"] == "sender")
    (nested,) = payment["cashOnDelivery"]
    require(set(nested) == {"orderNumber"} and re.fullmatch(r"onesell-[0-9a-f]{64}", nested["orderNumber"]))
    cursor = db.execute("INSERT OR IGNORE INTO orders(merchant, number, address, cargo) VALUES (?, ?, ?, ?)",
                        (profile["uid"], nested["orderNumber"], int(variant == "address"), json.dumps(body["cargo"])))
    if cursor.rowcount != 1:
        return error(609016)
    return ok({"data": {"state": "success", "requestID": cursor.lastrowid + setting(db, "wrong-request-id")}})


def journal(db, profile, body):
    require(set(body) == {"orderNumber"} and re.fullmatch(r"onesell-[0-9a-f]{64}", body["orderNumber"]))
    if setting(db, "journal-unavailable"):
        return error(100005, transport=429)
    order = db.execute("SELECT * FROM orders WHERE merchant=? AND number=?",
                       (profile["uid"], body["orderNumber"])).fetchone()
    if order is None or setting(db, "hide-journal"):
        return error(717001)
    identity = order["request_id"]
    row = {
        "orderNumber": order["number"], "orderId": str(identity + 300_000), "state": order["state"],
        "orderedDeliveryToAddress": bool(order["address"]),
        "documents": [{"id": identity, "type": "request", "state": "saved"}],
    }
    if not setting(db, "omit-customer"):
        row["customerUid"] = order["merchant"] if not setting(db, "foreign-customer") else "foreign"
    if setting(db, "wrong-number"):
        row["orderNumber"] = "onesell-" + "0" * 64
    if order["state"] in {"inway", "finished"}:
        row["documents"].append({"id": f"20-{identity + 700_000:011d}", "type": "shipping",
                                 "state": "in_way", "freightDirection": "straight"})
    rows = [row, row] if setting(db, "duplicated-journal") else [row]
    return 200, {"metadata": {"status": 200, "currentPage": 1, "nextPage": None,
                               "totalPages": 1}, "orders": rows}


ROUTES = {
    "/v1/oversized_cargo_thresholds.json": ("thresholds", thresholds),
    "/v2/calculator.json": ("calculator", calculator),
    "/v2/request.json": ("request", request),
    "/v3/orders.json": ("journal", journal),
}


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, _format, *args):
        return

    def _send(self, status_code, value):
        raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        if self.path not in ROUTES:
            self._send(*error(100001, transport=404))
            return
        try:
            require(self.headers.get_content_type() == "application/json")
            size = int(self.headers["Content-Length"])
            require(1 <= size <= 100_000)
            body = json.loads(self.rfile.read(size))
            profile = PROFILES.get(body.pop("sessionID"))
            require(profile is not None and body.pop("appkey") == profile["appkey"])
            name, method = ROUTES[self.path]
            with connect(self.server.db_path) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT INTO counts VALUES (?, 1) ON CONFLICT(kind) DO UPDATE SET calls=calls+1", (name,))
                reply = method(db, profile, body)
                lost = db.execute("DELETE FROM faults WHERE kind=?", ("drop-" + name,)).rowcount
            if lost:
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self._send(*reply)
        except (ValueError, KeyError, TypeError):
            self._send(*error(110004))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    args = parser.parse_args()
    if not args.db.is_absolute():
        parser.error("--db must be an absolute disposable path")
    initialize(args.db)
    with ThreadingHTTPServer(("127.0.0.1", PORT), Gateway) as server:
        server.db_path = args.db
        server.serve_forever()


if __name__ == "__main__":
    main()
