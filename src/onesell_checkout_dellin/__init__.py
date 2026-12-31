"""Delovye Linii road LTL draft carriage for an isolated checkout installation."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import hmac
from http.client import HTTPConnection, HTTPException
import json
import os
import re
from uuid import UUID
from zoneinfo import ZoneInfo

PORT = 8417
PATH = {
    "thresholds": "/v1/oversized_cargo_thresholds.json",
    "calculator": "/v2/calculator.json",
    "request": "/v2/request.json",
    "journal": "/v3/orders.json",
}
REFERENCE = re.compile(r"[A-Za-z0-9_.:/-]{1,100}")
REQUEST_REF = re.compile(r"dellin-request:([1-9][0-9]{0,18})")
WAYBILL_ID = re.compile(r"[1-9][0-9]*(?:-[0-9]+)*")
PARCEL_ID = re.compile(r"[a-z][a-z0-9-]{0,62}")
TERMINAL_ID = re.compile(r"[1-9][0-9]{0,11}")
UID = re.compile(r"0x[0-9a-fA-F]{32}")
PHONE = re.compile(r"\+7[0-9]{10}")
DECIMAL = re.compile(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,9})?")
QUOTE = re.compile(r"dl1:([1-9][0-9]{9,12}):([0-9a-f]{64}):([0-9.,]+)")
CAP = 4_000_000
TTL = timedelta(minutes=5)
TIMEZONE = ZoneInfo("Europe/Moscow")
ANONYMOUS_RU_RECEIVER = "0xAB91FEEA04F6D4AD48DF42161B6C2E7A"
STATES = {
    "draft": "pending", "processing": "pending",
    "waiting": "created", "pickup": "in_transit", "received": "in_transit", "received_warehousing": "in_transit",
    "inway": "in_transit", "arrived": "in_transit", "warehousing": "in_transit", "delivery": "in_transit",
    "accompanying_documents_return": "delivered", "finished": "delivered", "declined": "failed",
}


class Unavailable(ValueError):
    """The provider reply cannot establish a definite result."""


def _text(value, maximum):
    if not isinstance(value, str) or not 1 <= len(value) <= maximum or not value.isprintable():
        raise ValueError("shipping_text_invalid")
    if value != value.strip():
        raise ValueError("shipping_text_invalid")
    return value


def _matched(value, pattern):
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError("shipping_identifier_invalid")
    return value


def _number(value, low=1, high=10**9):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("shipping_number_invalid")
    return value


def _uuid(value):
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError("shipping_identifier_invalid")
    parsed = UUID(value)
    if not parsed.int or str(parsed) != value.lower():
        raise ValueError("shipping_identifier_invalid")
    return str(parsed)


def _decimal(value):
    if type(value) not in {str, int, Decimal} or not DECIMAL.fullmatch(str(value)):
        raise Unavailable("shipping_decimal_unconfirmed")
    return Decimal(value)


def _minor(value):
    minor = _decimal(value) * 100
    if minor != minor.to_integral_value() or minor > 999_999_999_999:
        raise Unavailable("shipping_amount_unconfirmed")
    return int(minor)


def _address(city, line):
    value = _text(line, 900)
    if value.casefold().startswith(city.casefold() + ","):
        return value
    return f"{city}, {value}"


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Unavailable("shipping_provider_response_invalid")
        result[key] = value
    return result


@dataclass(frozen=True)
class Parcel:
    identity: str
    length: int
    width: int
    height: int
    gross: int

    @property
    def volume(self):
        return self.length * self.width * self.height


def _parcels(dispatch):
    rows = dispatch["parcels"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("shipping_parcels_invalid")
    places = {}
    for row in rows:
        identity = _matched(row["parcel_id"], PARCEL_ID)
        dimensions = row["outer_mm"]
        if identity in places or set(dimensions) != {"length", "width", "height"}:
            raise ValueError("shipping_parcels_invalid")
        places[identity] = Parcel(identity, *(_number(dimensions[key], high=10_000) for key in
                                              ("length", "width", "height")), _number(row["gross_g"], high=5_000_000))
    return dict(sorted(places.items()))


def _cargo(parcels, limits, freight):
    oversized = [p for p in parcels if (
        Decimal(p.length) / 1000 > limits["oversizedLength"]
        or Decimal(p.width) / 1000 > limits["oversizedWidth"]
        or Decimal(p.height) / 1000 > limits["oversizedHeight"]
        or Decimal(p.gross) / 1000 > limits["oversizedWeight"]
    )]
    body = {
        "quantity": len(parcels),
        "length": max(p.length for p in parcels) / 1000,
        "width": max(p.width for p in parcels) / 1000,
        "height": max(p.height for p in parcels) / 1000,
        "weight": max(p.gross for p in parcels) / 1000,
        "totalWeight": sum(p.gross for p in parcels) / 1000,
        "totalVolume": sum(p.volume for p in parcels) / 10**9,
        "hazardClass": 0,
        "freightUID": freight,
    }
    if oversized:
        body["oversizedWeight"] = sum(p.gross for p in oversized) / 1000
        body["oversizedVolume"] = sum(p.volume for p in oversized) / 10**9
    return body


def _scope(context):
    return [context["tenant_id"], context["profile_id"], context["profile_version"]]


def _quote_digest(context, dispatch, method, point, expiry, prices):
    binding = [*_scope(context), dispatch, method, point, expiry, prices]
    key = context["secrets"]["app-key"].encode()
    return hmac.digest(key, b"1sell:dellin:quote:v1\0" + _json(binding), "sha256").hex()


def _intent(context, request):
    operation = _uuid(request["operation_id"])
    if request.get("sender_ref", operation) != operation:
        raise ValueError("shipping_reference_invalid")
    order = _text(request["order_id"], 256)
    selection = request["parcel_ids"]
    if not isinstance(selection, list) or not 1 <= len(selection) <= 100:
        raise ValueError("shipping_parcels_invalid")
    selection = sorted(_matched(item, PARCEL_ID) for item in selection)
    if len(set(selection)) != len(selection):
        raise ValueError("shipping_parcels_invalid")
    identity = sha256(_json([*_scope(context), order, operation, selection])).hexdigest()
    return "onesell-" + identity, selection


def _calendar_day(value):
    if not isinstance(value, str) or len(value) not in {10, 19}:
        raise Unavailable("shipping_eta_unconfirmed")
    try:
        if len(value) == 10:
            return date.fromisoformat(value)
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").date()
    except ValueError:
        raise Unavailable("shipping_eta_unconfirmed") from None


def _estimate_days(data, method, planned, quoted):
    dates = data["orderDates"]
    ready = dates.get("giveoutFromOspReceiver") or dates.get("arrivalToOspReceiver")
    latest = dates.get("giveoutFromOspReceiverMax") or ready
    first, last = _calendar_day(ready), _calendar_day(latest)
    if first < planned or last < first:
        raise Unavailable("shipping_eta_unconfirmed")
    if method == "door":
        # For road LTL the API returns the terminal-to-address leg as a duration.
        leg = timedelta(days=_number(data.get("deliveryTerm"), low=0, high=365))
        first, last = first + leg, last + leg
    return (_number((first - quoted).days, low=0, high=365), _number((last - quoted).days, low=0, high=365))


def _unknown(selection, request_ref=None):
    result = {"status": "unknown", "parcel_ids": selection}
    if request_ref is not None:
        result["external_id"] = request_ref
    return result


def _has_contract_price(value):
    if isinstance(value, dict):
        return value.get("contractPrice") is True or any(_has_contract_price(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_contract_price(item) for item in value)
    return False


class DellinCheckout:
    def manifest(self):
        items = [
            ("app-key", "Тестовый ключ приложения", "secret"),
            ("session-id", "Тестовый ID авторизованной сессии", "secret"),
            ("customer-uid", "UID заказчика в журнале", "text"),
            ("sender-counteragent", "ID отправителя в адресной книге", "integer"),
            ("sender-contact-id", "ID контактного лица отправителя", "integer"),
            ("sender-phone-id", "ID телефона отправителя", "integer"),
            ("origin-terminal", "Терминал отправления", "text"),
            ("origin-locality", "Город отправления", "text"),
            ("arrival-terminal", "Терминал выдачи", "text"),
            ("arrival-locality", "Город выдачи в терминале", "text"),
            ("freight-uid", "UID характера груза", "text"),
            ("volumetric-divisor", "Делитель объёмного веса (см³/кг)", "integer"),
        ]
        return {
            "contract": "checkout-adapter/v1", "kind": "shipping", "mode": "test", "adapter_id": "dellin",
            "adapter_version": "0.1.1", "title": "Деловые Линии", "countries": ["RU"], "currencies": ["RUB"],
            "methods": [{"id": "pickup-point", "title": "Терминал Деловых Линий", "delivery_mode": "pickup_point"},
                        {"id": "door", "title": "До адреса", "delivery_mode": "door"}],
            "capabilities": ["shipping.quote", "shipping.create", "shipping.lookup", "shipping.parcels",
                             "shipping.eta", "shipping.split", "shipping.tracking"],
            "fields": [{"id": field, "title": title, "type": kind, "required": True} for field, title, kind in items],
        }

    @staticmethod
    def _profile(context):
        if context["country"] != "RU" or context["currency"] != "RUB":
            raise ValueError("shipping_profile_scope_invalid")
        if os.getenv("ONESELL_DELLIN_REHEARSAL") != "1":
            raise ValueError("shipping_rehearsal_required")
        auth = {"appkey": _uuid(context["secrets"]["app-key"]), "sessionID": _uuid(context["secrets"]["session-id"])}
        settings = context["settings"]
        _uuid(settings["customer-uid"])
        _number(settings["sender-counteragent"], high=10**12)
        _number(settings["sender-contact-id"], high=10**12)
        _number(settings["sender-phone-id"], high=10**12)
        _matched(settings["origin-terminal"], TERMINAL_ID)
        _matched(settings["arrival-terminal"], TERMINAL_ID)
        _matched(settings["freight-uid"], UID)
        _text(settings["origin-locality"], 96)
        _text(settings["arrival-locality"], 96)
        _number(settings["volumetric-divisor"], low=1000, high=100000)
        return auth

    def check(self, context):
        self._profile(context)
        return "format_only"

    def _post(self, context, method, payload):
        auth = self._profile(context)
        connection = HTTPConnection("127.0.0.1", PORT, timeout=5)
        try:
            connection.request("POST", PATH[method], body=_json({**payload, **auth}),
                               headers={"Content-Type": "application/json", "Accept": "application/json"})
            response = connection.getresponse()
            if response.headers.get_content_type() != "application/json" or response.status not in (200, 400):
                raise Unavailable("shipping_provider_unavailable")
            body = response.read(CAP + 1)
        except (OSError, HTTPException):
            raise Unavailable("shipping_provider_unavailable") from None
        finally:
            connection.close()
        if len(body) > CAP:
            raise Unavailable("shipping_provider_response_invalid")
        result = json.loads(body, object_pairs_hook=_object, parse_float=Decimal)
        if not isinstance(result, dict):
            raise Unavailable("shipping_provider_response_invalid")
        return response.status, result

    def _success(self, context, method, payload):
        code, result = self._post(context, method, payload)
        if code != 200 or result.get("metadata", {}).get("status") != 200 or result.get("errors"):
            raise Unavailable("shipping_provider_unavailable")
        return result

    def _thresholds(self, context, day):
        result = self._success(context, "thresholds", {"serviceKind": "auto", "periodFrom": day.isoformat() + "T00:00:00"})
        rows = [row for row in result["data"] if row.get("serviceKind") == "auto"]
        if len(rows) != 1:
            raise Unavailable("shipping_thresholds_unconfirmed")
        limits = {key: _decimal(rows[0][key]) for key in
                  ("oversizedWidth", "oversizedLength", "oversizedHeight", "oversizedWeight")}
        if any(value <= 0 for value in limits.values()):
            raise Unavailable("shipping_thresholds_unconfirmed")
        return limits

    @staticmethod
    def _route(context, request, planned):
        settings, dispatch, method = context["settings"], request["dispatch"], request["method_id"]
        origin = _text(dispatch["origin"]["locality"], 96)
        city = _text(dispatch["destination"]["locality"], 96)
        if origin.casefold() != settings["origin-locality"].casefold():
            raise ValueError("shipping_route_invalid")
        if method == "pickup-point":
            if city.casefold() != settings["arrival-locality"].casefold() or city.casefold() == origin.casefold():
                raise ValueError("shipping_terminal_route_unavailable")
            arrival = {"variant": "terminal", "terminalID": settings["arrival-terminal"]}
        elif method == "door":
            arrival = {"variant": "address", "address": {"search": _address(city, dispatch["destination"]["address"])}}
        else:
            raise ValueError("shipping_method_unsupported")
        return {
            "deliveryType": {"type": "auto"},
            "derival": {"variant": "terminal", "terminalID": settings["origin-terminal"],
                        "produceDate": planned.isoformat()},
            "arrival": arrival,
        }

    def _estimate(self, context, route, cargo, method, planned, quoted):
        settings = context["settings"]
        result = self._success(context, "calculator", {
            "delivery": route, "cargo": cargo,
            "members": {"requester": {"role": "sender", "uid": settings["customer-uid"]}},
            "payment": {"type": "noncash", "paymentCitySearch": {"search": settings["origin-locality"]}},
        })["data"]
        selected = {name: result[name] for name in ("derival", "intercity", "arrival")}
        if (result.get("information") or _has_contract_price(selected)
                or any(section.get("price") is None for section in selected.values())):
            raise Unavailable("shipping_tariff_unconfirmed")
        point = None
        if method == "pickup-point":
            terminals = [entry for entry in selected["arrival"]["terminals"]
                         if entry.get("id") == settings["arrival-terminal"]]
            if len(terminals) != 1:
                raise Unavailable("shipping_terminal_unconfirmed")
            point = {"id": settings["arrival-terminal"], "label": _text(terminals[0]["name"], 128),
                     "address": _text(terminals[0]["address"], 256)}
        return (_minor(result["price"]), *_estimate_days(result, method, planned, quoted)), point

    def quote_shipping(self, context, request):
        self._profile(context)
        if request["currency"] != "RUB":
            raise ValueError("shipping_currency_invalid")
        now = datetime.now(timezone.utc)
        quoted = now.astimezone(TIMEZONE).date()
        planned = quoted + timedelta(days=1)
        dispatch, method = request["dispatch"], request["method_id"]
        route = self._route(context, request, planned)
        parcels = _parcels(dispatch)
        limits = self._thresholds(context, planned)
        prices, point = [], None
        for parcel in parcels.values():
            cargo = _cargo([parcel], limits, context["settings"]["freight-uid"])
            price, selected = self._estimate(context, route, cargo, method, planned, quoted)
            if point is not None and selected != point:
                raise Unavailable("shipping_terminal_unconfirmed")
            point = selected
            prices.append(price)
        amounts = ",".join(".".join(map(str, terms)) for terms in prices)
        expiry = int((now + TTL).timestamp())
        point_id = point["id"] if point else None
        digest = _quote_digest(context, dispatch, method, point_id, expiry, amounts)
        reference = f"dl1:{expiry}:{digest}:{amounts}"
        if len(reference) > 256:
            raise ValueError("shipping_quote_capacity")
        masses = []
        divisor = context["settings"]["volumetric-divisor"]
        for parcel in parcels.values():
            volume_g = (parcel.volume + divisor - 1) // divisor
            masses.append({"parcel_id": parcel.identity, "gross_g": parcel.gross,
                           "volumetric_g": volume_g, "chargeable_g": max(parcel.gross, volume_g)})
        return {"quote_ref": reference, "money": {"currency": "RUB", "minor_units": sum(terms[0] for terms in prices)},
                "expires_at": datetime.fromtimestamp(expiry, timezone.utc).isoformat(),
                "eta": {"min_days": max(terms[1] for terms in prices), "max_days": max(terms[2] for terms in prices)},
                "masses": masses, "points": [point] if point else []}

    def _shipment(self, context, request, order, selection):
        dispatch, method = request["dispatch"], request["method_id"]
        point = request.get("pickup_point_id")
        expected_point = context["settings"]["arrival-terminal"] if method == "pickup-point" else None
        reference = request["quote_ref"]
        if not isinstance(reference, str) or len(reference) > 256 or point != expected_point:
            raise ValueError("shipping_quote_invalid")
        match = QUOTE.fullmatch(reference)
        if match is None or not hmac.compare_digest(
            match[2], _quote_digest(context, dispatch, method, point, int(match[1]), match[3])
        ):
            raise ValueError("shipping_quote_invalid")
        quoted = (datetime.fromtimestamp(int(match[1]), timezone.utc) - TTL).astimezone(TIMEZONE).date()
        planned = quoted + timedelta(days=1)
        route = self._route(context, request, planned)
        parcels = _parcels(dispatch)
        if not set(selection) <= parcels.keys():
            raise ValueError("shipping_parcels_invalid")
        prices = dict(zip(parcels, (tuple(map(int, row.split("."))) for row in match[3].split(",")), strict=True))
        recipient, settings = request["recipient"], context["settings"]
        if method == "door" and _address(dispatch["destination"]["locality"], recipient["address"]) != (
            route["arrival"]["address"]["search"]
        ):
            raise ValueError("shipping_recipient_invalid")
        if method == "pickup-point" and recipient.get("address") is not None:
            raise ValueError("shipping_recipient_invalid")
        phone = _matched(recipient["phone"], PHONE)
        name = _text(recipient["name"], 255)
        if datetime.now(TIMEZONE).date() > planned:
            return None
        limits = self._thresholds(context, planned)
        cargo = _cargo([parcels[key] for key in selection], limits, settings["freight-uid"])
        estimate, _ = self._estimate(context, route, cargo, method, planned, quoted)
        if (estimate[0] != sum(prices[key][0] for key in selection)
                or estimate[2] > max(prices[key][2] for key in selection)):
            return None
        return {
            "inOrder": False,
            "delivery": route,
            "cargo": cargo,
            "members": {"requester": {"role": "sender", "uid": settings["customer-uid"]},
                        "sender": {"counteragentID": settings["sender-counteragent"],
                                   "contactIDs": [settings["sender-contact-id"]],
                                   "phoneIDs": [settings["sender-phone-id"]]},
                        "receiver": {"counteragent": {"form": ANONYMOUS_RU_RECEIVER, "isAnonym": True,
                                                     "phone": phone[1:], "name": name}}},
            "payment": {"type": "noncash", "primaryPayer": "sender", "cashOnDelivery": [{"orderNumber": order}]},
        }

    def _journal(self, context, request, order, selection, request_ref=None):
        code, result = self._post(context, "journal", {"orderNumber": order})
        meta, rows = result.get("metadata", {}), result.get("orders")
        if code == 400 or meta.get("status") == 400:
            errors = result.get("errors")
            if isinstance(errors, list) and len(errors) == 1 and str(errors[0].get("code")) == "717001":
                return None
            raise Unavailable("shipping_journal_unconfirmed")
        if (code != 200 or meta.get("status") != 200 or result.get("errors")
                or meta.get("currentPage") != 1 or meta.get("nextPage") is not None
                or meta.get("totalPages") not in (0, 1) or not isinstance(rows, list)):
            raise Unavailable("shipping_journal_unconfirmed")
        if not rows:
            return None
        if len(rows) != 1:
            raise Unavailable("shipping_journal_ambiguous")
        record = rows[0]
        if (record.get("orderNumber") != order or record.get("customerUid") != context["settings"]["customer-uid"]
                or record.get("orderedDeliveryToAddress") is not (request["method_id"] == "door")):
            raise Unavailable("shipping_journal_scope_mismatch")
        order_id = _matched(record.get("orderId"), REFERENCE)
        state = record.get("state")
        status = STATES.get(state, "unknown") if isinstance(state, str) else "unknown"
        if status == "unknown":
            raise Unavailable("shipping_journal_state_unconfirmed")
        docs = record.get("documents") or []
        if not isinstance(docs, list) or not all(isinstance(row, dict) for row in docs):
            raise Unavailable("shipping_journal_document_unconfirmed")
        requests = [doc.get("id") for doc in docs if doc.get("type") == "request"]
        if len(requests) != 1:
            raise Unavailable("shipping_journal_document_unconfirmed")
        identity = f"dellin-request:{_number(requests[0], high=10**18)}"
        if request_ref is not None and request_ref != identity:
            raise Unavailable("shipping_journal_document_unconfirmed")
        report = {"status": status, "external_id": identity, "parcel_ids": selection}
        waybills = [doc.get("id") for doc in docs if doc.get("type") == "shipping"
                    and doc.get("freightDirection") in (None, "straight")]
        if status in {"created", "in_transit", "delivered"} and len(waybills) == 1:
            value = waybills[0]
            number = str(value) if type(value) is int else value
            if isinstance(number, str) and len(number) <= 64 and WAYBILL_ID.fullmatch(number) and number != order_id:
                report["tracking_number"] = number
        return report

    def lookup_shipment(self, context, request):
        order, selection = _intent(context, request)
        request_ref = request.get("external_id")
        if request_ref is not None and (not isinstance(request_ref, str) or not REQUEST_REF.fullmatch(request_ref)):
            return _unknown(selection)
        try:
            return self._journal(context, request, order, selection, request_ref) or _unknown(selection, request_ref)
        except (ValueError, KeyError, TypeError, AttributeError):
            return _unknown(selection, request_ref)

    def create_shipment(self, context, request):
        if request.get("external_id") is not None:
            return self.lookup_shipment(context, request)
        order, selection = _intent(context, request)
        request_ref = None
        try:
            previous = self._journal(context, request, order, selection)
            if previous is not None:
                return previous
            body = self._shipment(context, request, order, selection)
            if body is None:
                return {"status": "failed", "parcel_ids": selection}
            confirmation = self._success(context, "request", body)["data"]
            if confirmation.get("state") != "success":
                return _unknown(selection)
            identity = _number(confirmation.get("requestID"), high=10**18)
            request_ref = f"dellin-request:{identity}"
            return self._journal(context, request, order, selection, request_ref) or _unknown(selection, request_ref)
        except (ValueError, KeyError, TypeError, AttributeError):
            return _unknown(selection, request_ref)


def factory():
    return DellinCheckout()
