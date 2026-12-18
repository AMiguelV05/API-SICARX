"""Reglas puras de envio gratis por zona (app/services/shipping_rules.py). Sin BD ni HTTP."""
from decimal import Decimal

import pytest

from app.core.config import settings
from app.services import shipping_rules as sr


@pytest.fixture(autouse=True)
def _shipping_settings(monkeypatch):
    """Fija los settings para no depender del .env local."""
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_ZIP_CODES", "48970,48972,48974")
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_CITY", "Cihuatlán")
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_FEE_MXN", Decimal("30"))
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_FREE_FROM_MXN", Decimal("300"))
    monkeypatch.setattr(settings, "SHIPPING_NATIONAL_FREE_FROM_MXN", Decimal("1500"))
    monkeypatch.setattr(settings, "SHIPPING_FREE_MAX_ORDER_PCT", Decimal("10"))
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_CENTER_LAT", 19.244391)
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_CENTER_LNG", -104.570807)
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_RADIUS_KM", 4.0)
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_NEIGHBORHOODS", "Centro,El Brasil,Villa de las Flores,Educadores de México")


# --- zone_for ---------------------------------------------------------------------------


@pytest.mark.parametrize("city", ["Cihuatlán", "CIHUATLAN", "cihuatlan ", "  Cihuatlan"])
def test_zone_for_local_city_variants(city):
    assert sr.zone_for({"zipCode": "48970", "city": city}) == sr.LOCAL


@pytest.mark.parametrize("zip_code", ["48972", "48974", " 48970 "])
def test_zone_for_other_local_zip_codes(zip_code):
    assert sr.zone_for({"zipCode": zip_code, "city": "Cihuatlán"}) == sr.LOCAL


def test_zone_for_local_zip_but_other_city_is_national():
    assert sr.zone_for({"zipCode": "48970", "city": "Barra de Navidad"}) == sr.NATIONAL


def test_zone_for_local_city_but_other_zip_is_national():
    assert sr.zone_for({"zipCode": "48987", "city": "Cihuatlán"}) == sr.NATIONAL


@pytest.mark.parametrize(
    "snapshot",
    [
        {},
        {"zipCode": "48970"},
        {"city": "Cihuatlán"},
        {"zipCode": None, "city": None},
        {"zipCode": "", "city": ""},
    ],
)
def test_zone_for_missing_fields_is_national(snapshot):
    assert sr.zone_for(snapshot) == sr.NATIONAL


def test_zone_for_honors_zip_codes_setting(monkeypatch):
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_ZIP_CODES", " 48987 , ")
    assert sr.zone_for({"zipCode": "48987", "city": "Cihuatlán"}) == sr.LOCAL
    assert sr.zone_for({"zipCode": "48970", "city": "Cihuatlán"}) == sr.NATIONAL


def test_zone_for_honors_city_setting(monkeypatch):
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_CITY", "Barra de Navidad")
    assert sr.zone_for({"zipCode": "48970", "city": "barra de navidad"}) == sr.LOCAL
    assert sr.zone_for({"zipCode": "48970", "city": "Cihuatlán"}) == sr.NATIONAL


# --- local_option -----------------------------------------------------------------------


def test_local_option_below_threshold_charges_fee():
    option = sr.local_option(Decimal("299.99"))
    assert option["optionId"] == "local"
    assert option["price"] == "30.00"
    assert option["regularPrice"] == "30.00"
    assert option["isFree"] is False
    assert option["carrier"] is None
    assert option["serviceDescription"] == "Entrega local"
    assert option["currency"] == "MXN"


@pytest.mark.parametrize("base", [Decimal("300"), Decimal("300.00"), Decimal("300.01"), Decimal("5000")])
def test_local_option_free_from_threshold(base):
    option = sr.local_option(base)
    assert option["optionId"] == sr.LOCAL_OPTION_ID == "local"
    assert option["price"] == "0.00"
    assert option["regularPrice"] == "30.00"
    assert option["isFree"] is True


def test_local_option_honors_fee_setting(monkeypatch):
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_FEE_MXN", Decimal("45.5"))
    option = sr.local_option(Decimal("100"))
    assert option["price"] == "45.50"
    assert option["regularPrice"] == "45.50"


# --- threshold_for / is_eligible / free_shipping_info -----------------------------------


def test_threshold_for():
    assert sr.threshold_for(sr.LOCAL) == Decimal("300.00")
    assert sr.threshold_for(sr.NATIONAL) == Decimal("1500.00")


@pytest.mark.parametrize(
    ("zone", "base", "eligible"),
    [
        (sr.LOCAL, Decimal("299.99"), False),
        (sr.LOCAL, Decimal("300"), True),
        (sr.LOCAL, Decimal("300.01"), True),
        (sr.NATIONAL, Decimal("1499.99"), False),
        (sr.NATIONAL, Decimal("1500"), True),
        (sr.NATIONAL, Decimal("1500.01"), True),
        # Una base que redondea al umbral cuenta como alcanzada (se cuantiza a centavos).
        (sr.LOCAL, Decimal("299.995"), True),
    ],
)
def test_is_eligible(zone, base, eligible):
    assert sr.is_eligible(zone, base) is eligible


@pytest.mark.parametrize(
    ("zone", "base", "remaining"),
    [
        (sr.LOCAL, Decimal("299.99"), Decimal("0.01")),
        (sr.LOCAL, Decimal("300"), Decimal("0.00")),
        (sr.LOCAL, Decimal("450"), Decimal("0.00")),
        (sr.LOCAL, Decimal("0"), Decimal("300.00")),
        (sr.NATIONAL, Decimal("1499.99"), Decimal("0.01")),
        (sr.NATIONAL, Decimal("1500"), Decimal("0.00")),
        (sr.NATIONAL, Decimal("2000"), Decimal("0.00")),
        (sr.NATIONAL, Decimal("1000"), Decimal("500.00")),
    ],
)
def test_free_shipping_info(zone, base, remaining):
    info = sr.free_shipping_info(zone, base)
    assert info["threshold"] == sr.threshold_for(zone)
    assert info["base"] == base.quantize(Decimal("0.01"))
    assert info["remaining"] == remaining
    assert info["remaining"] >= 0


# --- delivery_days ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rate", "expected"),
    [
        ({"deliveryDays": 3}, 3),
        ({"deliveryDays": "4"}, 4),
        ({"deliveryDays": 0}, 0),
        ({"deliveryDate": {"dateDifference": 5}}, 5),
        ({"deliveryDate": {"dateDifference": "2"}}, 2),
        # deliveryDays gana sobre deliveryDate y deliveryEstimate
        ({"deliveryDays": 2, "deliveryDate": {"dateDifference": 6}, "deliveryEstimate": "7 días"}, 2),
        # deliveryDate gana sobre deliveryEstimate
        ({"deliveryDate": {"dateDifference": 1}, "deliveryEstimate": "5-7 días"}, 1),
        ({"deliveryEstimate": "2-3 días"}, 2),
        ({"deliveryEstimate": "1 día"}, 1),
        ({"deliveryEstimate": "Día siguiente"}, 1),
        ({"deliveryEstimate": "día siguiente hábil"}, 1),
        ({"deliveryEstimate": "Next day"}, 1),
        ({"deliveryEstimate": "Mañana"}, 1),
        # Valor invalido en deliveryDays cae a los siguientes campos
        ({"deliveryDays": "n/a", "deliveryEstimate": "3 días"}, 3),
        ({"deliveryDate": {"dateDifference": None}, "deliveryEstimate": "4 días"}, 4),
        ({"deliveryEstimate": "Estándar"}, None),
        ({"deliveryEstimate": ""}, None),
        ({"deliveryEstimate": None}, None),
        ({"deliveryDate": "2026-12-20"}, None),
        ({}, None),
    ],
)
def test_delivery_days(rate, expected):
    assert sr.delivery_days(rate) == expected


# --- estimated_delivery_date ------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"deliveryDate": {"date": "2026-12-29", "dateDifference": 11}}, "2026-12-29"),
        ({"deliveryDate": {"date": "2026-12-29 23:30:00"}}, "2026-12-29"),
        ({"deliveryDate": {"date": "0000-00-00"}}, None),
        ({"deliveryDate": {"date": ""}}, None),
        ({"deliveryDate": {"date": None}}, None),
        ({"deliveryDate": {}}, None),
        ({"deliveryDate": None}, None),
        ({"deliveryEstimate": "2-3 días"}, None),
    ],
)
def test_estimated_delivery_date(raw, expected):
    assert sr.estimated_delivery_date(raw) == expected


# --- pick_free_option -------------------------------------------------------------------


def _dated(option_id, regular_price, date, days):
    return {**_opt(option_id, regular_price, days), "estimatedDeliveryDate": date}


def test_pick_free_option_uses_date_not_carrier_text():
    """Caso real: SCM "5-10 días" (habiles) llega despues que UPS "9-11 días" (naturales)."""
    ups = {**_dated("ups", "11.60", "2026-12-29", 11), "deliveryEstimate": "9-11 días"}
    scm = {**_dated("scm", "145.00", "2027-01-01", 14), "deliveryEstimate": "5-10 días"}
    assert sr.pick_free_option([scm, ups], Decimal("1696")) is ups


def test_pick_free_option_earlier_date_wins_when_days_tie_or_disagree():
    early = _dated("early", "140.00", "2026-12-21", 4)
    cheap = _dated("cheap", "100.00", "2026-12-22", 3)
    assert sr.pick_free_option([cheap, early], Decimal("1500")) is early


def test_pick_free_option_same_date_goes_to_cheapest():
    a, b = _dated("a", "140.00", "2026-12-22", 3), _dated("b", "100.00", "2026-12-22", 4)
    assert sr.pick_free_option([a, b], Decimal("1500")) is b


def test_pick_free_option_falls_back_to_days_if_a_candidate_has_no_date():
    dated, undated = _dated("dated", "100.00", "2026-12-22", 4), _opt("undated", "140.00", 2)
    assert sr.pick_free_option([dated, undated], Decimal("1500")) is undated


def _opt(option_id, regular_price, days):
    return {"optionId": option_id, "regularPrice": regular_price, "deliveryDays": days}


def test_pick_free_option_below_national_threshold_is_none():
    options = [_opt("a", "100.00", 2)]
    assert sr.pick_free_option(options, Decimal("1499.99")) is None


def test_pick_free_option_empty_list_is_none():
    assert sr.pick_free_option([], Decimal("2000")) is None


def test_pick_free_option_at_threshold_is_eligible():
    options = [_opt("a", "100.00", 2)]
    assert sr.pick_free_option(options, Decimal("1500"))["optionId"] == "a"


def test_pick_free_option_fastest_within_cap_wins_even_if_not_cheapest():
    # base 2000 -> tope 200
    options = [
        _opt("cheap_slow", "90.00", 5),
        _opt("mid_fast", "180.00", 2),
        _opt("at_cap", "200.00", 3),
    ]
    assert sr.pick_free_option(options, Decimal("2000"))["optionId"] == "mid_fast"


def test_pick_free_option_cap_is_inclusive():
    options = [_opt("cheap_slow", "90.00", 5), _opt("at_cap_fast", "200.00", 1)]
    assert sr.pick_free_option(options, Decimal("2000"))["optionId"] == "at_cap_fast"


def test_pick_free_option_faster_above_cap_not_chosen():
    options = [
        _opt("express", "200.01", 1),
        _opt("standard", "150.00", 4),
    ]
    assert sr.pick_free_option(options, Decimal("2000"))["optionId"] == "standard"


def test_pick_free_option_tie_in_days_picks_cheaper():
    options = [
        _opt("b", "160.00", 2),
        _opt("a", "120.00", 2),
        _opt("c", "190.00", 2),
    ]
    assert sr.pick_free_option(options, Decimal("2000"))["optionId"] == "a"


def test_pick_free_option_all_unknown_days_picks_cheapest_candidate():
    options = [
        _opt("b", "150.00", None),
        _opt("a", "110.00", None),
        _opt("over_cap", "50000.00", None),
    ]
    assert sr.pick_free_option(options, Decimal("2000"))["optionId"] == "a"


def test_pick_free_option_known_days_beat_unknown():
    options = [
        _opt("unknown_cheap", "50.00", None),
        _opt("known", "190.00", 6),
    ]
    assert sr.pick_free_option(options, Decimal("2000"))["optionId"] == "known"


def test_pick_free_option_no_candidate_within_cap_picks_cheapest_overall():
    options = [
        _opt("fast", "400.00", 1),
        _opt("cheapest", "250.00", 5),
        _opt("unknown", "300.00", None),
    ]
    assert sr.pick_free_option(options, Decimal("2000"))["optionId"] == "cheapest"


def test_pick_free_option_accepts_str_and_decimal_prices():
    options = [
        _opt("str_price", "115.00", 3),
        _opt("decimal_price", Decimal("199.99"), 2),
        _opt("float_price", 210.5, 1),
    ]
    assert sr.pick_free_option(options, Decimal("2000"))["optionId"] == "decimal_price"


def test_pick_free_option_cap_follows_pct_setting(monkeypatch):
    monkeypatch.setattr(settings, "SHIPPING_FREE_MAX_ORDER_PCT", Decimal("15"))
    # base 2000 -> tope 300
    options = [_opt("slow", "100.00", 6), _opt("fast", "290.00", 1)]
    assert sr.pick_free_option(options, Decimal("2000"))["optionId"] == "fast"


def test_pick_free_option_returns_original_dict():
    fast = _opt("fast", "115.00", 1)
    options = [_opt("slow", "100.00", 5), fast]
    assert sr.pick_free_option(options, Decimal("2000")) is fast


# --- local_review_reasons ---------------------------------------------------------------

# Centroides de geocodes.envia.com.
CP_48972 = (19.243573, -104.561203)  # ~1 km del centro
EL_BARRITO = (19.253611, -104.646111)  # ~8 km
BARRA_DE_NAVIDAD = (19.206170, -104.679733)  # ~12 km


@pytest.mark.parametrize("neighborhood", ["El Brasil", "Col. El Brasil", "colonia el brasil", "VILLA DE LAS FLORES",
                                          "Fracc. Villa de las Flores", "Educadores de Mexico", "Centro"])
def test_local_review_known_neighborhood_without_coordinates_is_clean(neighborhood):
    assert sr.local_review_reasons({"neighborhood": neighborhood}) == []


def test_local_review_nearby_coordinates_are_clean():
    lat, lng = CP_48972
    assert sr.local_review_reasons({"neighborhood": "El Brasil", "latitude": lat, "longitude": lng}) == []


@pytest.mark.parametrize("coords", [EL_BARRITO, BARRA_DE_NAVIDAD])
def test_local_review_far_coordinates_are_flagged(coords):
    lat, lng = coords
    assert sr.local_review_reasons({"neighborhood": "El Brasil", "latitude": lat, "longitude": lng}) == [sr.OUTSIDE_RADIUS]


@pytest.mark.parametrize("neighborhood", ["Barra de Navidad", "Melaque", "", None])
def test_local_review_unknown_neighborhood_is_flagged(neighborhood):
    assert sr.local_review_reasons({"neighborhood": neighborhood}) == [sr.UNKNOWN_NEIGHBORHOOD]


def test_local_review_both_signals():
    lat, lng = BARRA_DE_NAVIDAD
    assert sr.local_review_reasons({"neighborhood": "Barra", "latitude": str(lat), "longitude": str(lng)}) == [
        sr.OUTSIDE_RADIUS, sr.UNKNOWN_NEIGHBORHOOD,
    ]


@pytest.mark.parametrize("lat, lng", [(None, -104.5), ("x", "y"), (float("nan"), -104.5)])
def test_local_review_ignores_missing_or_invalid_coordinates(lat, lng):
    assert sr.local_review_reasons({"neighborhood": "El Brasil", "latitude": lat, "longitude": lng}) == []


def test_local_review_radius_is_configurable(monkeypatch):
    monkeypatch.setattr(settings, "SHIPPING_LOCAL_RADIUS_KM", 15.0)
    lat, lng = BARRA_DE_NAVIDAD
    assert sr.local_review_reasons({"neighborhood": "El Brasil", "latitude": lat, "longitude": lng}) == []
