"""Cotizacion y cobro de envio en el checkout: POST /shipping/quotes, `shipping` en POST /orders
y el uso de la cotizacion al generar la guia en el admin. envia.com se mockea en la frontera
del servicio (shipping_service.fetch_rates / generate_shipping_label)."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

from app.core.config import settings
from app.core.security import create_client_token
from app.models.client import ClientAddress
from app.models.order import Order
from app.models.shipping_quote import ShippingQuote
from app.schemas.admin import ShippingGenerateRequest, ShippingQuoteRequest
from app.services import admin_service, order_status_notification_service, shipping_service
from app.services.order_service import build_order_payload
from tests.conftest import make_client_account, make_product

ADDRESS = {
    "street": "Av. Juárez", "extNumber": "100", "neighborhood": "Centro", "city": "Monterrey",
    "county": "Monterrey", "state": "Nuevo León", "zipCode": "64000",
}
CONTACT = {"name": "Ana López", "phone": "8112345678", "email": "ana@example.com"}

RATES = [
    {"carrier": "fedex", "service": "ground", "serviceDescription": "FedEx Ground", "deliveryEstimate": "3 días", "totalPrice": 150.0, "currency": "MXN"},
    {"carrier": "fedex", "service": "express", "serviceDescription": "FedEx Express", "deliveryEstimate": "1 día", "totalPrice": 300.0, "currency": "MXN"},
    {"carrier": "dhl", "service": "x", "totalPrice": 100.0, "currency": "MXN"},
    {"carrier": "estafeta", "service": "x", "totalPrice": 180.0, "currency": "MXN"},
    {"carrier": "redpack", "service": "x", "totalPrice": 200.0, "currency": "MXN"},
    {"carrier": "paquetexpress", "service": "x", "totalPrice": 210.0, "currency": "MXN"},
    {"carrier": "ups", "service": "x", "totalPrice": 400.0, "currency": "MXN"},
    {"carrier": "gratis", "service": "x", "totalPrice": 0, "currency": "MXN"},  # se descarta
]


@pytest.fixture(autouse=True)
def checkout_settings(monkeypatch):
    monkeypatch.setattr(settings, "SHIPPING_CHECKOUT_ENABLED", True)
    monkeypatch.setattr(settings, "SHIPPING_MARGIN_PERCENT", Decimal("10"))
    monkeypatch.setattr(settings, "SHIPPING_MARGIN_FIXED_MXN", Decimal("5"))
    monkeypatch.setattr(settings, "SHIPPING_QUOTE_CARRIERS", "")


class FakeEnvia:
    def __init__(self):
        self.rates = list(RATES)
        self.error: Exception | None = None
        self.calls: list[dict] = []

    async def __call__(self, origin, destination, packages, *, context, carriers=None):
        self.calls.append({"destination": destination, "packages": packages, "carriers": carriers})
        if self.error:
            raise self.error
        return self.rates


@pytest.fixture
def envia(monkeypatch):
    fake = FakeEnvia()
    monkeypatch.setattr(shipping_service, "fetch_rates", fake)
    return fake


async def _products(db, *, with_dims=True, n=1):
    products = []
    for _ in range(n):
        extra = dict(package_weight_kg=Decimal("2.000"), package_length_cm=Decimal("30"), package_width_cm=Decimal("20"),
                     package_height_cm=Decimal("10")) if with_dims else {}
        products.append(make_product(price=Decimal("100.00"), stock=Decimal("50"), **extra))
    db.add_all(products)
    await db.flush()
    return products


def _cart(products, qty=2):
    return [{"uuid": p.sicar_uuid, "quantity": qty} for p in products]


async def _quote(api, products, qty=2, address=None, headers=None, address_uuid=None):
    body = {"products": _cart(products, qty)}
    if address_uuid:
        body["addressUuid"] = address_uuid
    else:
        body["address"] = address or ADDRESS
    r = await api.post("/v1/shipping/quotes", json=body, headers=headers or {})
    assert r.status_code == 201, r.text
    return r.json()


def _order_body(products, qty=2, shipping=None, address=None, delivery_type="DELIVERYMAN"):
    delivery = {"contactInfo": CONTACT, "deliveryType": delivery_type}
    if delivery_type == "DELIVERYMAN":
        delivery["address"] = address or ADDRESS
    body = {"products": _cart(products, qty), "deliveryInfo": delivery}
    if shipping is not None:
        body["shipping"] = shipping
    return body


# --- POST /shipping/quotes

async def test_quote_shortlists_cheapest_per_carrier_with_margin_and_reuses(api, db, envia):
    products = await _products(db)
    quote = await _quote(api, products, qty=3)

    assert quote["status"] == "QUOTED" and quote["reason"] is None
    # Mas barata por paqueteria, top 5, precio = tarifa * 1.10 + 5
    assert [(o["carrier"], o["price"]) for o in quote["options"]] == [
        ("dhl", 115.0), ("fedex", 170.0), ("estafeta", 203.0), ("redpack", 225.0), ("paquetexpress", 236.0),
    ]
    assert [o["optionId"] for o in quote["options"]] == ["1", "2", "3", "4", "5"]
    assert "carrierPrice" not in quote["options"][0]

    [call] = envia.calls
    assert call["destination"]["postalCode"] == "64000" and call["destination"]["state"] == "NLE"
    assert len(call["packages"]) == 1 and call["packages"][0]["weight"] == 6.0  # 3 piezas de 2 kg en una caja

    again = await _quote(api, products, qty=3)
    assert again["quoteUuid"] == quote["quoteUuid"] and len(envia.calls) == 1  # reusada, sin llamar a envia


async def test_quote_missing_dimensions_skips_envia(api, db, envia):
    with_dims = await _products(db)
    without = await _products(db, with_dims=False)
    quote = await _quote(api, with_dims + without)
    assert quote["status"] == "NOT_QUOTABLE" and quote["reason"] == "MISSING_DIMENSIONS"
    assert quote["missingDimensions"] == [without[0].sicar_uuid]
    assert quote["options"] == [] and envia.calls == []


@pytest.mark.parametrize("error,rates,reason", [
    (HTTPException(status_code=502, detail="envia caido"), None, "UPSTREAM_ERROR"),
    (httpx.ConnectError("sin red"), None, "UPSTREAM_ERROR"),
    (None, [], "NO_RATES"),
])
async def test_quote_without_rates_is_not_quotable(api, db, envia, error, rates, reason):
    envia.error = error
    if rates is not None:
        envia.rates = rates
    products = await _products(db)
    quote = await _quote(api, products)
    assert (quote["status"], quote["reason"]) == ("NOT_QUOTABLE", reason)


async def test_quote_rejects_unavailable_product(api, db, envia):
    [p] = await _products(db)
    p.is_active = False
    await db.flush()
    r = await api.post("/v1/shipping/quotes", json={"products": _cart([p]), "address": ADDRESS})
    assert r.status_code == 409


# --- POST /orders

async def test_order_charges_chosen_option(api, db, envia):
    products = await _products(db)
    quote = await _quote(api, products)
    fedex = next(o for o in quote["options"] if o["carrier"] == "fedex")

    r = await api.post("/v1/orders", json=_order_body(products, shipping={"quoteUuid": quote["quoteUuid"], "optionId": fedex["optionId"]}))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["deliveryCost"] == 170.0 and body["total"] == 370.0  # 2 x 100 + 170

    order = await db.scalar(select(Order).where(Order.uuid == body["orderUuid"]))
    assert order.total == Decimal("370.00") and order.subtotal == Decimal("200.00") and order.delivery_cost == Decimal("170.00")
    assert order.shipping_quote["status"] == "QUOTED"
    assert (order.shipping_quote["carrier"], order.shipping_quote["service"], order.shipping_quote["carrierPrice"]) == ("fedex", "ground", "150.0")
    assert order.shipping_quote["packages"][0]["weightKg"] == 4.0

    public = (await api.get(f"/v1/orders/guest/{order.uuid}")).json()
    assert public["deliveryCost"] == 170.0
    assert public["shippingQuote"]["carrier"] == "fedex" and "carrierPrice" not in public["shippingQuote"]


async def test_build_order_payload_adds_shipping_after_discount():
    p = make_product(price=Decimal("100.00"))
    payload = build_order_payload({p.sicar_uuid: p}, {p.sicar_uuid: 1}, {}, 1, "pl", "c",
                                  discount_amount=Decimal("50.00"), shipping_amount=Decimal("30.00"))
    dto = payload["ecOrderDto"]
    assert (dto["subtotal"], dto["discountAmount"], dto["shippingAmount"], dto["total"]) == ("100.00", "50.00", "30.00", "80.00")


async def test_order_requires_shipping_when_quotable(api, db, envia):
    products = await _products(db)
    r = await api.post("/v1/orders", json=_order_body(products))
    assert r.status_code == 409 and "cotízalo" in r.json()["detail"]


async def _expire(db, quote_uuid):
    await db.execute(update(ShippingQuote).where(ShippingQuote.uuid == quote_uuid).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))


@pytest.mark.parametrize("case,fragment", [
    ("expired", "expiró"),
    ("cart_changed", "carrito cambió"),
    ("address_changed", "dirección de entrega cambió"),
    ("bad_option", "opción de envío elegida no existe"),
    ("unknown_quote", "no es válida"),
])
async def test_order_rejects_quote_that_does_not_match(api, db, envia, case, fragment):
    products = await _products(db)
    quote = await _quote(api, products)
    shipping = {"quoteUuid": quote["quoteUuid"], "optionId": "1"}
    kwargs = {}
    if case == "expired":
        await _expire(db, quote["quoteUuid"])
    elif case == "cart_changed":
        kwargs["qty"] = 3
    elif case == "address_changed":
        kwargs["address"] = {**ADDRESS, "zipCode": "64001"}
    elif case == "bad_option":
        shipping["optionId"] = "99"
    elif case == "unknown_quote":
        shipping["quoteUuid"] = "no-existe"
    r = await api.post("/v1/orders", json=_order_body(products, shipping=shipping, **kwargs))
    assert r.status_code == 409 and fragment in r.json()["detail"], r.text
    assert await db.scalar(select(Order).where(Order.guest_email == CONTACT["email"])) is None


async def test_account_quote_cannot_be_used_by_another_caller(api, db, envia):
    client = make_client_account()
    db.add(client)
    await db.flush()
    address = ClientAddress(client_account_id=client.id, street=ADDRESS["street"], ext_number="100", neighborhood="Centro",
                            city="Monterrey", county="Monterrey", state="Nuevo León", zip_code="64000")
    db.add(address)
    await db.flush()
    headers = {"X-Client-Token": create_client_token(client.uuid)}
    products = await _products(db)

    quote = await _quote(api, products, headers=headers, address_uuid=address.uuid)
    assert quote["status"] == "QUOTED"

    shipping = {"quoteUuid": quote["quoteUuid"], "optionId": "1"}
    guest_body = _order_body(products, shipping=shipping)
    account_body = _order_body(products, shipping=shipping)
    del account_body["deliveryInfo"]["address"]
    account_body["deliveryInfo"]["addressUuid"] = address.uuid

    # Un invitado con el mismo carrito y la misma direccion no puede usar la cotizacion de la cuenta.
    # (El 409 hace rollback en la sesion compartida: los bodies se arman antes.)
    r = await api.post("/v1/orders", json=guest_body)
    assert r.status_code == 409

    r = await api.post("/v1/orders", json=account_body, headers=headers)
    assert r.status_code == 201, r.text
    assert r.json()["deliveryCost"] == 115.0


async def test_missing_dimensions_order_is_free_and_manual(api, db, envia):
    products = await _products(db, with_dims=False)
    r = await api.post("/v1/orders", json=_order_body(products))
    assert r.status_code == 201, r.text
    assert r.json()["deliveryCost"] is None and r.json()["total"] == 200.0
    order = await db.scalar(select(Order).where(Order.uuid == r.json()["orderUuid"]))
    assert order.delivery_cost is None
    assert order.shipping_quote == {"quoteUuid": None, "status": "MANUAL", "reason": "MISSING_DIMENSIONS", "zone": "NATIONAL"}


async def test_not_quotable_quote_lets_order_through_without_cost(api, db, envia):
    envia.rates = []
    products = await _products(db)
    quote = await _quote(api, products)
    r = await api.post("/v1/orders", json=_order_body(products, shipping={"quoteUuid": quote["quoteUuid"]}))
    assert r.status_code == 201, r.text
    order = await db.scalar(select(Order).where(Order.uuid == r.json()["orderUuid"]))
    assert order.delivery_cost is None and order.total == Decimal("200.00")
    assert order.shipping_quote["status"] == "MANUAL" and order.shipping_quote["reason"] == "NO_RATES"


async def test_flag_off_keeps_previous_behavior(api, db, envia, monkeypatch):
    monkeypatch.setattr(settings, "SHIPPING_CHECKOUT_ENABLED", False)
    products = await _products(db)
    r = await api.post("/v1/orders", json=_order_body(products))
    assert r.status_code == 201, r.text
    order = await db.scalar(select(Order).where(Order.uuid == r.json()["orderUuid"]))
    assert order.delivery_cost is None and order.shipping_quote is None and order.total == Decimal("200.00")


async def test_pickup_rejects_shipping(api, db, envia):
    products = await _products(db)
    r = await api.post("/v1/orders", json=_order_body(products, delivery_type="PICKUP", shipping={"quoteUuid": "x"}))
    assert r.status_code == 400


# --- Admin: la guia usa la cotizacion guardada

async def _paid_complete_order(api, db, envia) -> Order:
    products = await _products(db)
    quote = await _quote(api, products)
    r = await api.post("/v1/orders", json=_order_body(products, shipping={"quoteUuid": quote["quoteUuid"], "optionId": "2"}))
    assert r.status_code == 201, r.text
    order = await db.scalar(select(Order).where(Order.uuid == r.json()["orderUuid"]))
    order.dispatch_status = "COMPLETE"
    await db.flush()
    return order


async def test_admin_generate_defaults_to_checkout_choice(api, db, envia, monkeypatch):
    order = await _paid_complete_order(api, db, envia)
    captured = {}

    async def fake_generate(order_, boxes, carrier, service, origin_overrides=None):
        captured.update(boxes=boxes, carrier=carrier, service=service)
        return {"carrier": carrier, "service": service, "totalPrice": 160.0, "currency": "MXN",
                "weight": boxes[0]["weight"], "length": boxes[0]["length"], "width": boxes[0]["width"],
                "height": boxes[0]["height"], "generatedAt": datetime.now(timezone.utc).isoformat()}

    async def no_notify(order_):
        return None

    monkeypatch.setattr(shipping_service, "generate_shipping_label", fake_generate)
    monkeypatch.setattr(order_status_notification_service, "notify_order_dispatched", no_notify)

    await admin_service.generate_shipping_label(db, order.uuid, ShippingGenerateRequest())
    assert (captured["carrier"], captured["service"]) == ("fedex", "ground")
    # Las cajas que se empacaron al cotizar: 2 piezas de 30x20x10, con holgura -> 30x22x22.
    assert captured["boxes"] == [{"weight": 4.0, "length": 30.0, "width": 22.0, "height": 22.0}]
    assert order.dispatch_status == "DISPATCHED"


async def test_admin_quote_rejects_partial_dimensions(api, db, envia):
    order = await _paid_complete_order(api, db, envia)
    with pytest.raises(HTTPException) as exc:
        await admin_service.quote_shipping(db, order.uuid, ShippingQuoteRequest(weight=1))
    assert exc.value.status_code == 422


# --- fetch_rates: filtro de paqueterias

async def test_fetch_rates_only_queries_configured_carriers(monkeypatch):
    async def carriers():
        return ["fedex", "dhl", "estafeta"]

    asked = []

    def handler(request: httpx.Request):
        import json
        asked.append(json.loads(request.content)["carrier"])
        return httpx.Response(200, json={"meta": "rate", "data": [{"carrier": "dhl", "service": "x", "totalPrice": 99, "currency": "MXN"}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(shipping_service, "_fetch_available_carriers", carriers)
    monkeypatch.setattr(shipping_service.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))

    rates = await shipping_service.fetch_rates({}, {}, [], context="prueba", carriers=["DHL"])
    assert asked == ["dhl"] and rates[0]["totalPrice"] == 99.0


# --- Envio gratis por zona (shipping_rules)

LOCAL_ADDRESS = {
    "street": "Hidalgo", "extNumber": "10", "neighborhood": "El Brasil", "city": "Cihuatlán",
    "county": "Cihuatlán", "state": "Jalisco", "zipCode": "48970",
}

# Con margen 10 % + 5: fedex ground 115, fedex express 137, dhl 148, estafeta 225.
ZONE_RATES = [
    {"carrier": "fedex", "service": "ground", "deliveryEstimate": "5 días", "totalPrice": 100.0, "currency": "MXN"},
    {"carrier": "fedex", "service": "express", "deliveryEstimate": "1 día", "totalPrice": 120.0, "currency": "MXN"},
    {"carrier": "dhl", "service": "x", "deliveryEstimate": "2-3 días", "totalPrice": 130.0, "currency": "MXN"},
    {"carrier": "estafeta", "service": "x", "deliveryEstimate": "Día siguiente", "totalPrice": 200.0, "currency": "MXN"},
]


@pytest.fixture(autouse=True)
def zone_settings(monkeypatch):
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_ZIP_CODES", "48970,48972,48974")
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_CITY", "Cihuatlán")
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_FEE_MXN", Decimal("30"))
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_FREE_FROM_MXN", Decimal("300"))
    monkeypatch.setattr(settings, "SHIPPING_NATIONAL_FREE_FROM_MXN", Decimal("1500"))
    monkeypatch.setattr(settings, "SHIPPING_FREE_MAX_ORDER_PCT", Decimal("10"))


async def _account_with_address(db, address=ADDRESS):
    client = make_client_account()
    db.add(client)
    await db.flush()
    row = ClientAddress(client_account_id=client.id, street=address["street"], ext_number=address["extNumber"],
                        neighborhood=address["neighborhood"], city=address["city"], county=address["county"],
                        state=address["state"], zip_code=address["zipCode"])
    db.add(row)
    await db.flush()
    return {"X-Client-Token": create_client_token(client.uuid)}, row.uuid


def _account_order_body(products, qty, address_uuid, shipping=None, coupon=None):
    body = _order_body(products, qty, shipping=shipping)
    del body["deliveryInfo"]["address"]
    body["deliveryInfo"]["addressUuid"] = address_uuid
    if coupon:
        body["couponCode"] = coupon
    return body


async def test_local_below_threshold_charges_fixed_fee_without_envia(api, db, envia):
    products = await _products(db)
    quote = await _quote(api, products, qty=2, address=LOCAL_ADDRESS)

    assert quote["zone"] == "LOCAL" and quote["status"] == "QUOTED"
    assert quote["freeShipping"] == {"threshold": 300.0, "base": 200.0, "remaining": 100.0}
    [option] = quote["options"]
    assert option["optionId"] == "local" and option["serviceDescription"] == "Entrega local"
    assert (option["price"], option["regularPrice"], option["isFree"]) == (30.0, 30.0, False)
    assert envia.calls == []

    r = await api.post("/v1/orders", json=_order_body(products, 2, shipping={"quoteUuid": quote["quoteUuid"], "optionId": "local"},
                                                      address=LOCAL_ADDRESS))
    assert r.status_code == 201, r.text
    assert r.json()["deliveryCost"] == 30.0 and r.json()["total"] == 230.0
    order = await db.scalar(select(Order).where(Order.uuid == r.json()["orderUuid"]))
    assert order.shipping_quote["zone"] == "LOCAL" and order.shipping_quote["isFree"] is False
    assert order.shipping_quote["packages"] is None


async def test_local_from_threshold_is_free_even_without_dimensions(api, db, envia):
    products = await _products(db, with_dims=False)
    quote = await _quote(api, products, qty=3, address=LOCAL_ADDRESS)
    [option] = quote["options"]
    assert (option["price"], option["regularPrice"], option["isFree"]) == (0.0, 30.0, True)
    assert quote["freeShipping"]["remaining"] == 0.0 and envia.calls == []

    r = await api.post("/v1/orders", json=_order_body(products, 3, shipping={"quoteUuid": quote["quoteUuid"], "optionId": "local"},
                                                      address=LOCAL_ADDRESS))
    assert r.status_code == 201, r.text
    assert r.json()["deliveryCost"] == 0.0 and r.json()["total"] == 300.0
    order = await db.scalar(select(Order).where(Order.uuid == r.json()["orderUuid"]))
    assert order.delivery_cost == Decimal("0.00")
    assert order.shipping_quote["isFree"] is True and order.shipping_quote["regularPrice"] == "30.00"


async def test_local_order_without_shipping_requires_quote(api, db, envia):
    products = await _products(db, with_dims=False)
    r = await api.post("/v1/orders", json=_order_body(products, 2, address=LOCAL_ADDRESS))
    assert r.status_code == 409


@pytest.mark.parametrize("override", [{"city": "Barra de Navidad"}, {"zipCode": "48987"}])
async def test_local_zip_or_city_mismatch_is_national(api, db, envia, override):
    products = await _products(db)
    quote = await _quote(api, products, address={**LOCAL_ADDRESS, **override})
    assert quote["zone"] == "NATIONAL" and len(envia.calls) == 1


async def test_national_from_threshold_frees_fastest_cheap_option(api, db, envia):
    envia.rates = list(ZONE_RATES)
    products = await _products(db)
    quote = await _quote(api, products, qty=15)  # base 1500, tope 150

    assert quote["zone"] == "NATIONAL" and quote["freeShipping"]["remaining"] == 0.0
    # fedex express (137, 1 dia) gana aunque no es la mas barata ni la mas barata de su paqueteria:
    # se agrega al frente. estafeta (1 dia) queda fuera del tope.
    assert [(o["optionId"], o["carrier"], o["price"], o["regularPrice"], o["isFree"]) for o in quote["options"]] == [
        ("1", "fedex", 0.0, 137.0, True),
        ("2", "fedex", 115.0, 115.0, False),
        ("3", "dhl", 148.0, 148.0, False),
        ("4", "estafeta", 225.0, 225.0, False),
    ]

    r = await api.post("/v1/orders", json=_order_body(products, 15, shipping={"quoteUuid": quote["quoteUuid"], "optionId": "1"}))
    assert r.status_code == 201, r.text
    assert r.json()["deliveryCost"] == 0.0 and r.json()["total"] == 1500.0
    order = await db.scalar(select(Order).where(Order.uuid == r.json()["orderUuid"]))
    assert order.shipping_quote["zone"] == "NATIONAL" and order.shipping_quote["isFree"] is True
    assert order.shipping_quote["service"] == "express" and order.shipping_quote["regularPrice"] == "137.00"


async def test_national_paid_option_still_charged_when_free_exists(api, db, envia):
    envia.rates = list(ZONE_RATES)
    products = await _products(db)
    quote = await _quote(api, products, qty=15)
    r = await api.post("/v1/orders", json=_order_body(products, 15, shipping={"quoteUuid": quote["quoteUuid"], "optionId": "4"}))
    assert r.status_code == 201, r.text
    assert r.json()["deliveryCost"] == 225.0 and r.json()["total"] == 1725.0


async def test_national_without_cheap_option_frees_cheapest(api, db, envia):
    envia.rates = list(ZONE_RATES)
    products = await _products(db)
    for p in products:
        p.price = Decimal("70.00")
    await db.flush()
    quote = await _quote(api, products, qty=22)  # base 1540, tope 154: candidatas 115/137/148
    assert quote["options"][0]["regularPrice"] == 137.0 and quote["options"][0]["isFree"]

    envia.rates = [r for r in ZONE_RATES if r["carrier"] == "estafeta"]
    quote = await _quote(api, products, qty=23)  # sin candidatas en el tope: la mas barata
    assert [(o["regularPrice"], o["isFree"]) for o in quote["options"]] == [(225.0, True)]


async def test_national_below_threshold_has_no_free_option(api, db, envia):
    envia.rates = list(ZONE_RATES)
    products = await _products(db)
    quote = await _quote(api, products, qty=14)
    assert quote["freeShipping"] == {"threshold": 1500.0, "base": 1400.0, "remaining": 100.0}
    assert not any(o["isFree"] for o in quote["options"])


async def test_coupon_lowers_base_below_threshold(api, db, envia):
    from app.models.coupon import Coupon
    db.add(Coupon(code="MENOS200", discount_type="FIXED_AMOUNT", discount_value=Decimal("200"), scope_type="ORDER"))
    envia.rates = list(ZONE_RATES)
    headers, address_uuid = await _account_with_address(db)
    products = await _products(db)

    body = {"products": _cart(products, 15), "addressUuid": address_uuid}
    r = await api.post("/v1/shipping/quotes", json={**body, "couponCode": "menos200"}, headers=headers)
    assert r.status_code == 201, r.text
    with_coupon = r.json()
    assert with_coupon["couponApplied"] is True and with_coupon["freeShipping"]["base"] == 1300.0
    assert not any(o["isFree"] for o in with_coupon["options"])

    r = await api.post("/v1/shipping/quotes", json={**body, "couponCode": "NOEXISTE"}, headers=headers)
    assert r.status_code == 201 and r.json()["couponApplied"] is False and r.json()["freeShipping"]["base"] == 1500.0

    # Cotizacion sin cupon (gratis) usada en un pedido con cupon -> 409.
    r = await api.post("/v1/shipping/quotes", json=body, headers=headers)
    no_coupon = r.json()
    assert no_coupon["options"][0]["isFree"] and no_coupon["quoteUuid"] != with_coupon["quoteUuid"]
    order_body = _account_order_body(products, 15, address_uuid, shipping={"quoteUuid": no_coupon["quoteUuid"], "optionId": "1"},
                                     coupon="MENOS200")
    r = await api.post("/v1/orders", json=order_body, headers=headers)
    assert r.status_code == 409 and "cupón" in r.json()["detail"]


async def test_coupon_quote_used_with_same_coupon(api, db, envia):
    from app.models.coupon import Coupon
    db.add(Coupon(code="MENOS200", discount_type="FIXED_AMOUNT", discount_value=Decimal("200"), scope_type="ORDER"))
    envia.rates = list(ZONE_RATES)
    headers, address_uuid = await _account_with_address(db)
    products = await _products(db)

    r = await api.post("/v1/shipping/quotes", json={"products": _cart(products, 15), "addressUuid": address_uuid, "couponCode": "MENOS200"},
                       headers=headers)
    quote = r.json()
    order_body = _account_order_body(products, 15, address_uuid, shipping={"quoteUuid": quote["quoteUuid"], "optionId": "1"},
                                     coupon="menos200")
    r = await api.post("/v1/orders", json=order_body, headers=headers)
    assert r.status_code == 201, r.text
    assert r.json()["deliveryCost"] == 115.0 and r.json()["total"] == 1415.0


async def test_guest_quote_with_coupon_is_rejected(api, db, envia):
    products = await _products(db)
    r = await api.post("/v1/shipping/quotes", json={"products": _cart(products), "address": ADDRESS, "couponCode": "X"})
    assert r.status_code == 400


@pytest.mark.parametrize("new_price, expected", [(Decimal("90.00"), 409), (Decimal("101.00"), 201)])
async def test_price_change_rechecks_free_shipping_eligibility(api, db, envia, new_price, expected):
    envia.rates = list(ZONE_RATES)
    products = await _products(db)
    quote = await _quote(api, products, qty=15)
    assert quote["options"][0]["isFree"]
    body = _order_body(products, 15, shipping={"quoteUuid": quote["quoteUuid"], "optionId": "1"})

    await db.execute(update(type(products[0])).where(type(products[0]).id == products[0].id).values(price=new_price))
    r = await api.post("/v1/orders", json=body)
    assert r.status_code == expected, r.text
    if expected == 201:
        assert r.json()["deliveryCost"] == 0.0  # sigue elegible: se respeta la opcion gratis cotizada


async def test_quote_reuse_requires_same_base(api, db, envia):
    envia.rates = list(ZONE_RATES)
    products = await _products(db)
    first = await _quote(api, products, qty=15)
    await db.execute(update(type(products[0])).where(type(products[0]).id == products[0].id).values(price=Decimal("90.00")))
    second = await _quote(api, products, qty=15)
    assert second["quoteUuid"] != first["quoteUuid"] and len(envia.calls) == 2
    assert not any(o["isFree"] for o in second["options"])


async def test_admin_label_rejected_for_local_order(api, db, envia):
    products = await _products(db)
    quote = await _quote(api, products, qty=2, address=LOCAL_ADDRESS)
    r = await api.post("/v1/orders", json=_order_body(products, 2, shipping={"quoteUuid": quote["quoteUuid"], "optionId": "local"},
                                                      address=LOCAL_ADDRESS))
    order = await db.scalar(select(Order).where(Order.uuid == r.json()["orderUuid"]))
    order.dispatch_status = "COMPLETE"
    await db.flush()
    for call in (admin_service.quote_shipping(db, order.uuid, ShippingQuoteRequest()),
                 admin_service.generate_shipping_label(db, order.uuid, ShippingGenerateRequest())):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 409 and "Entrega local" in exc.value.detail


async def test_local_order_flags_address_for_review_without_rejecting(api, db, envia, monkeypatch):
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_NEIGHBORHOODS", "El Brasil,Centro")
    products = await _products(db)
    suspicious = {**LOCAL_ADDRESS, "neighborhood": "Barra de Navidad", "latitude": 19.206170, "longitude": -104.679733}
    clean = {**LOCAL_ADDRESS, "latitude": 19.243573, "longitude": -104.561203}

    uuids = {}
    for name, address in (("suspicious", suspicious), ("clean", clean)):
        quote = await _quote(api, products, qty=2, address=address)
        r = await api.post("/v1/orders", json=_order_body(products, 2, shipping={"quoteUuid": quote["quoteUuid"], "optionId": "local"},
                                                          address=address))
        assert r.status_code == 201, r.text
        uuids[name] = r.json()["orderUuid"]

    flagged = await db.scalar(select(Order).where(Order.uuid == uuids["suspicious"]))
    assert flagged.shipping_quote["zoneReview"] is True
    assert flagged.shipping_quote["zoneReviewReasons"] == ["OUTSIDE_RADIUS", "UNKNOWN_NEIGHBORHOOD"]
    # Solo para el personal: la vista del cliente (y los webhooks, que usan OrderPublic) no lo llevan.
    from app.schemas.shipping import OrderShippingQuotePublic
    public = OrderShippingQuotePublic.model_validate(flagged.shipping_quote).model_dump(by_alias=True)
    assert "zoneReview" not in public and "zoneReviewReasons" not in public
    ok = await db.scalar(select(Order).where(Order.uuid == uuids["clean"]))
    assert ok.shipping_quote["zoneReview"] is False and ok.shipping_quote["zoneReviewReasons"] == []

    _, docs = await admin_service.list_orders_admin(db, status_filter=None, dispatch_status=None, client_email=None, client_uuid=None,
                                                    include_deleted=False, limit=50, offset=0, zone_review=True)
    assert [o.uuid for o in docs] == [uuids["suspicious"]]
    _, docs = await admin_service.list_orders_admin(db, status_filter=None, dispatch_status=None, client_email=None, client_uuid=None,
                                                    include_deleted=False, limit=50, offset=0, zone_review=False)
    assert [o.uuid for o in docs] == [uuids["clean"]]


async def test_estimated_delivery_date_is_shown_and_saved_in_order(api, db, envia):
    """Las fechas de envia.com (no el texto) deciden la gratis, y la misma fecha va en la
    cotizacion y en el pedido."""
    from app.schemas.shipping import OrderShippingQuotePublic

    envia.rates = [
        {"carrier": "scm", "service": "ground", "deliveryEstimate": "5-10 días", "deliveryDays": 14,
         "estimatedDeliveryDate": "2027-01-01", "totalPrice": 100.0, "currency": "MXN"},
        {"carrier": "ups", "service": "saver", "deliveryEstimate": "9-11 días", "deliveryDays": 11,
         "estimatedDeliveryDate": "2026-12-29", "totalPrice": 120.0, "currency": "MXN"},
    ]
    products = await _products(db)
    quote = await _quote(api, products, qty=15)
    assert [(o["carrier"], o["estimatedDeliveryDate"], o["isFree"]) for o in quote["options"]] == [
        ("ups", "2026-12-29", True), ("scm", "2027-01-01", False),
    ]

    r = await api.post("/v1/orders", json=_order_body(products, 15, shipping={"quoteUuid": quote["quoteUuid"], "optionId": "1"}))
    assert r.status_code == 201, r.text
    order = await db.scalar(select(Order).where(Order.uuid == r.json()["orderUuid"]))
    assert order.shipping_quote["estimatedDeliveryDate"] == "2026-12-29"
    assert OrderShippingQuotePublic.model_validate(order.shipping_quote).estimated_delivery_date == "2026-12-29"


async def test_fetch_rates_parses_estimated_delivery_date(monkeypatch):
    class Response:
        status_code = 200

        def json(self):
            return {"meta": "rate", "data": [
                {"carrier": "ups", "service": "saver", "totalPrice": 11.6, "deliveryEstimate": "9-11 días",
                 "deliveryDate": {"date": "2026-12-29", "dateDifference": 11, "timeUnit": "days", "time": "23:30"}},
            ]}

    async def catalog():
        return ["ups"]

    async def post(attempt, **kwargs):
        return Response()

    monkeypatch.setattr(shipping_service, "_fetch_available_carriers", catalog)
    monkeypatch.setattr(shipping_service, "request_with_backoff", post)
    [rate] = await shipping_service.fetch_rates({}, {}, [], context="prueba")
    assert (rate["estimatedDeliveryDate"], rate["deliveryDays"]) == ("2026-12-29", 11)
