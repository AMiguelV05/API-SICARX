"""Reglas de envio gratis por zona (puras: sin BD ni HTTP).

- LOCAL (cabecera de Cihuatlan): CP en SHIPPING_LOCAL_ZIP_CODES **y** ciudad = SHIPPING_LOCAL_CITY.
  Tarifa fija SHIPPING_LOCAL_FEE_MXN, gratis desde SHIPPING_LOCAL_FREE_FROM_MXN. Sin envia.com.
- NATIONAL: cotizacion de envia.com; desde SHIPPING_NATIONAL_FREE_FROM_MXN una opcion sale
  gratis: la mas rapida de las que cuestan <= SHIPPING_FREE_MAX_ORDER_PCT % de la base; si
  ninguna entra en ese tope, la mas barata.

La base es el subtotal de productos (IVA incluido) menos el descuento del cupon.
Ver docs/superpowers/specs/2026-12-17-envio-gratis-por-zona-design.md.
"""
import math
import re
import unicodedata
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from app.core.config import settings

Zone = Literal["LOCAL", "NATIONAL"]
LOCAL: Zone = "LOCAL"
NATIONAL: Zone = "NATIONAL"
LOCAL_OPTION_ID = "local"

_CENT = Decimal("0.01")
_FIRST_INT = re.compile(r"\d+")
_NEXT_DAY = re.compile(r"(dia|day)\s+siguiente|siguiente\s+dia|next\s+day|manana", re.IGNORECASE)


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP)


def norm(value) -> str:
    """Mayusculas, sin acentos, solo A-Z0-9 (misma normalizacion de destination_key)."""
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def local_zip_codes() -> set[str]:
    return {z.strip() for z in settings.SHIPPING_LOCAL_ZIP_CODES.split(",") if z.strip()}


def zone_for(snapshot: dict) -> Zone:
    """LOCAL solo si coinciden CP y ciudad (snapshot ClientAddressPublic camelCase). Cualquier
    discrepancia cae en NATIONAL: se cotiza con envia.com, nunca se rechaza."""
    zip_code = str(snapshot.get("zipCode") or "").strip()
    if zip_code in local_zip_codes() and norm(snapshot.get("city")) == norm(settings.SHIPPING_LOCAL_CITY):
        return LOCAL
    return NATIONAL


OUTSIDE_RADIUS = "OUTSIDE_RADIUS"
UNKNOWN_NEIGHBORHOOD = "UNKNOWN_NEIGHBORHOOD"
# Prefijos que la gente escribe antes del nombre de la colonia ("Col. El Brasil").
_NEIGHBORHOOD_PREFIXES = {"COL", "COLONIA", "FRACC", "FRACCIONAMIENTO", "BARRIO", "BO", "UNIDAD", "U"}
_EARTH_RADIUS_KM = 6371.0


def _neighborhood_key(value) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii").upper()
    words = re.findall(r"[A-Z0-9]+", text)
    while words and words[0] in _NEIGHBORHOOD_PREFIXES:
        words = words[1:]
    return "".join(words)


def _distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Haversine."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def _coordinate(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def local_review_reasons(snapshot: dict) -> list[str]:
    """Senales de que una direccion LOCAL quiza no este en la cabecera; la tienda la revisa
    antes de despachar (el repartidor solo entrega en la cabecera). Nunca rechaza: todos los
    datos los manda el cliente. Sin coordenadas, esa senal no aplica."""
    reasons = []
    lat, lng = _coordinate(snapshot.get("latitude")), _coordinate(snapshot.get("longitude"))
    if lat is not None and lng is not None:
        distance = _distance_km(lat, lng, settings.SHIPPING_LOCAL_CENTER_LAT, settings.SHIPPING_LOCAL_CENTER_LNG)
        if distance > settings.SHIPPING_LOCAL_RADIUS_KM:
            reasons.append(OUTSIDE_RADIUS)
    known = {_neighborhood_key(n) for n in settings.SHIPPING_LOCAL_NEIGHBORHOODS.split(",") if n.strip()}
    if _neighborhood_key(snapshot.get("neighborhood")) not in known:
        reasons.append(UNKNOWN_NEIGHBORHOOD)
    return reasons


def threshold_for(zone: Zone) -> Decimal:
    return money(settings.SHIPPING_LOCAL_FREE_FROM_MXN if zone == LOCAL else settings.SHIPPING_NATIONAL_FREE_FROM_MXN)


def is_eligible(zone: Zone, base: Decimal) -> bool:
    return money(base) >= threshold_for(zone)


def free_shipping_info(zone: Zone, base: Decimal) -> dict:
    threshold = threshold_for(zone)
    base = money(base)
    return {"threshold": threshold, "base": base, "remaining": max(threshold - base, Decimal("0.00"))}


def local_option(base: Decimal) -> dict:
    """La unica opcion de la zona LOCAL (mismo shape que las opciones de envia.com)."""
    regular = money(settings.SHIPPING_LOCAL_FEE_MXN)
    free = is_eligible(LOCAL, base)
    return {
        "optionId": LOCAL_OPTION_ID,
        "carrier": None,
        "service": None,
        "serviceDescription": "Entrega local",
        "deliveryEstimate": None,
        "deliveryDays": None,
        "estimatedDeliveryDate": None,
        "carrierPrice": None,
        "regularPrice": str(regular),
        "price": str(Decimal("0.00") if free else regular),
        "isFree": free,
        "currency": "MXN",
    }


def delivery_days(rate: dict) -> int | None:
    """Dias de entrega de una tarifa de envia.com: deliveryDate.dateDifference si viene; si no,
    el primer entero del texto deliveryEstimate ("2-3 dias" -> 2, "dia siguiente" -> 1)."""
    if rate.get("deliveryDays") is not None:
        try:
            return int(rate["deliveryDays"])
        except (TypeError, ValueError):
            pass
    delivery_date = rate.get("deliveryDate")
    if isinstance(delivery_date, dict) and delivery_date.get("dateDifference") is not None:
        try:
            return int(delivery_date["dateDifference"])
        except (TypeError, ValueError):
            pass
    estimate = rate.get("deliveryEstimate")
    if not isinstance(estimate, str):
        return None
    plain = unicodedata.normalize("NFKD", estimate).encode("ascii", "ignore").decode("ascii")
    match = _FIRST_INT.search(plain)
    if match:
        return int(match.group())
    if _NEXT_DAY.search(plain):
        return 1
    return None


def estimated_delivery_date(raw: dict) -> str | None:
    """Fecha estimada de entrega (ISO "YYYY-MM-DD") de una tarifa cruda de envia.com:
    deliveryDate.date. Es la que ve el cliente: el texto deliveryEstimate mezcla dias habiles
    y naturales segun la paqueteria y no sirve para comparar. None si falta o es invalida."""
    delivery_date = raw.get("deliveryDate")
    value = delivery_date.get("date") if isinstance(delivery_date, dict) else None
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()[:10]).isoformat()
    except ValueError:
        return None


def pick_free_option(options: list[dict], base: Decimal) -> dict | None:
    """Opcion NATIONAL que sale gratis (None si la base no llega al umbral o no hay opciones).
    `options` traen `regularPrice` (lo que se cobraria), `estimatedDeliveryDate` y `deliveryDays`
    (None = desconocidos).

    Candidatas: regularPrice <= SHIPPING_FREE_MAX_ORDER_PCT % de la base. De ellas gana la que
    llega antes segun `estimatedDeliveryDate`, la misma fecha que ve el cliente (dateDifference
    de envia.com se redondea por horas y puede empatar fechas distintas). Si a alguna candidata
    le falta la fecha, se comparan por `deliveryDays`. Empate: la mas barata. Las de entrega
    desconocida solo ganan si ninguna la tiene. Sin candidatas: la mas barata de todas."""
    if not options or not is_eligible(NATIONAL, base):
        return None
    cap = money(base) * settings.SHIPPING_FREE_MAX_ORDER_PCT / 100
    price = lambda o: Decimal(str(o["regularPrice"]))  # noqa: E731
    candidates = [o for o in options if price(o) <= cap]
    if not candidates:
        return min(options, key=price)
    if all(o.get("estimatedDeliveryDate") for o in candidates):
        return min(candidates, key=lambda o: (o["estimatedDeliveryDate"], price(o)))
    known = [o for o in candidates if o.get("deliveryDays") is not None]
    if known:
        return min(known, key=lambda o: (o["deliveryDays"], price(o)))
    return min(candidates, key=price)
