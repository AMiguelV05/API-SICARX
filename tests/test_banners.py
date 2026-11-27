"""Banners: subida de imagenes (/v1/admin/banners/images), CRUD de /v1/admin/banners, lectura
publica GET /v1/banners y limpieza de imagenes huerfanas. R2 se simula en la frontera de
r2_storage (put_object/delete_object); Pillow corre de verdad."""
import io
import uuid as uuid_lib
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from PIL import Image
from sqlalchemy import select

from app.core.config import settings
from app.core.database import get_db
from app.core.security import create_admin_token
from app.models.audit_log import AdminAuditLog
from app.models.banner import Banner, BannerImage
from app.schemas.admin_auth import AdminUserCreate
from app.services import admin_auth_service, banner_image_service, r2_storage

BASE = "/v1/admin/banners"


@pytest.fixture
async def client(db):
    from app.main import app

    async def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def r2(monkeypatch):
    """R2 configurado y simulado: guarda lo subido y lo borrado."""
    monkeypatch.setattr(settings, "MEDIA_R2_ACCOUNT_ID", "acct")
    monkeypatch.setattr(settings, "MEDIA_R2_ACCESS_KEY_ID", "key")
    monkeypatch.setattr(settings, "MEDIA_R2_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setattr(settings, "MEDIA_R2_BUCKET", "media")
    monkeypatch.setattr(settings, "MEDIA_PUBLIC_BASE_URL", "https://media.example.com")
    state = {"put": {}, "deleted": []}

    async def fake_put(key, body, content_type, cache_control):
        state["put"][key] = (body, content_type, cache_control)

    async def fake_delete(key):
        state["deleted"].append(key)

    monkeypatch.setattr(r2_storage, "put_object", fake_put)
    monkeypatch.setattr(r2_storage, "delete_object", fake_delete)
    return state


async def _headers(db, role: str = "staff") -> dict:
    admin = await admin_auth_service.create_admin_user(
        db, AdminUserCreate(email=f"{role}-banners@example.com", name=f"Admin {role}", password="correcta123", role=role)
    )
    return {"Authorization": f"Bearer {create_admin_token(admin.uuid)}"}


def _image_bytes(width: int, height: int, fmt: str = "PNG") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(out, fmt)
    return out.getvalue()


async def _image(db, placement: str = "HOME_HERO", variant: str = "DESKTOP", **overrides) -> BannerImage:
    image_uuid = str(uuid_lib.uuid4())
    row = BannerImage(
        uuid=image_uuid, storage_key=f"banners/{image_uuid}.webp", width=1920, height=600, size_bytes=1000,
        placement=placement, variant=variant, **overrides,
    )
    db.add(row)
    await db.flush()
    return row


async def _create(client, headers, db, **overrides) -> dict:
    placement = overrides.get("placement", "HOME_HERO")
    if "desktopImageUuid" not in overrides:
        overrides["desktopImageUuid"] = (await _image(db, placement)).uuid
    payload = {"placement": "HOME_HERO", "title": "Buen Fin", "altText": "Hasta 30% en herramientas", **overrides}
    response = await client.post(BASE, json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _iso(dt: datetime) -> str:
    return dt.isoformat()


# --- Subida de imagenes -------------------------------------------------------------------


async def _upload(client, headers, data: bytes, placement="HOME_HERO", variant="DESKTOP", filename="a.png"):
    return await client.post(
        f"{BASE}/images", headers=headers,
        data={"placement": placement, "variant": variant},
        files={"file": (filename, data, "application/octet-stream")},
    )


async def test_upload_converts_to_webp_at_target_width(client, db, r2):
    headers = await _headers(db)
    response = await _upload(client, headers, _image_bytes(2400, 750))

    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["width"], body["height"]) == (1920, 600)
    assert body["placement"] == "HOME_HERO" and body["variant"] == "DESKTOP"
    assert body["url"].startswith("https://media.example.com/banners/") and body["url"].endswith(".webp")

    key = body["url"].removeprefix("https://media.example.com/")
    stored, content_type, cache_control = r2["put"][key]
    assert content_type == "image/webp" and "immutable" in cache_control
    with Image.open(io.BytesIO(stored)) as img:
        assert img.format == "WEBP" and img.size == (1920, 600)
    assert body["sizeBytes"] == len(stored)


async def test_upload_keeps_smaller_image_within_min_size(client, db, r2):
    headers = await _headers(db)
    response = await _upload(client, headers, _image_bytes(800, 800, "JPEG"), placement="HOME_PROMO", variant="MOBILE")
    assert response.status_code == 201, response.text
    assert (response.json()["width"], response.json()["height"]) == (800, 800)


RED, GREEN, BLUE = (200, 30, 30), (30, 200, 30), (30, 30, 200)


def _banded_image_bytes(width: int, height: int, bands: list[tuple[int, tuple]]) -> bytes:
    """Franjas horizontales: [(alto, color), ...] de arriba hacia abajo."""
    img = Image.new("RGB", (width, height))
    top = 0
    for band_height, color in bands:
        img.paste(color, (0, top, width, top + band_height))
        top += band_height
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def _stored_image(r2, body: dict) -> Image.Image:
    stored, _, _ = r2["put"][body["url"].removeprefix("https://media.example.com/")]
    return Image.open(io.BytesIO(stored)).convert("RGB")


def _close(pixel: tuple, color: tuple) -> bool:
    return all(abs(a - b) <= 12 for a, b in zip(pixel, color))  # WebP con perdida


async def test_upload_other_ratio_is_center_cropped(client, db, r2):
    headers = await _headers(db)
    # 1920x1080 -> recorte centrado de 1920x600 (y de 240 a 840): solo la franja roja.
    data = _banded_image_bytes(1920, 1080, [(240, BLUE), (600, RED), (240, GREEN)])
    response = await _upload(client, headers, data)

    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["width"], body["height"]) == (1920, 600)
    img = _stored_image(r2, body)
    assert img.size == (1920, 600)
    for xy in [(5, 5), (1914, 5), (960, 300), (5, 594), (1914, 594)]:
        assert _close(img.getpixel(xy), RED), xy


async def test_upload_uses_admin_crop_area(client, db, r2):
    headers = await _headers(db)
    data = _banded_image_bytes(2000, 2000, [(625, GREEN), (1375, BLUE)])
    response = await client.post(
        f"{BASE}/images", headers=headers,
        data={"placement": "HOME_HERO", "variant": "DESKTOP", "cropX": "0", "cropY": "0",
              "cropWidth": "2000", "cropHeight": "626"},  # 1 px de mas por redondeo del cropper
        files={"file": ("a.png", data, "application/octet-stream")},
    )

    assert response.status_code == 201, response.text
    img = _stored_image(r2, response.json())
    assert img.size == (1920, 600)
    for xy in [(5, 5), (960, 300), (5, 594), (1914, 594)]:
        assert _close(img.getpixel(xy), GREEN), xy


@pytest.mark.parametrize("crop", [
    {"cropX": "0", "cropY": "0", "cropWidth": "1920"},  # incompleto
    {"cropX": "5000", "cropY": "0", "cropWidth": "1920", "cropHeight": "600"},  # fuera de la imagen
    {"cropX": "0", "cropY": "0", "cropWidth": "800", "cropHeight": "250"},  # area muy chica
])
async def test_upload_rejects_invalid_crop(client, db, r2, crop):
    headers = await _headers(db)
    response = await client.post(
        f"{BASE}/images", headers=headers,
        data={"placement": "HOME_HERO", "variant": "DESKTOP", **crop},
        files={"file": ("a.png", _image_bytes(2400, 750), "application/octet-stream")},
    )
    assert response.status_code == 422, response.text
    assert r2["put"] == {}


@pytest.mark.parametrize("data, expected", [
    (b"no soy una imagen", 415),
    (_image_bytes(1920, 600, "GIF"), 415),
    (_image_bytes(1000, 312), 422),  # muy chica
    (_image_bytes(1000, 1000), 422),  # el recorte centrado (1000x312) queda muy chico
])
async def test_upload_rejects_invalid_images(client, db, r2, data, expected):
    headers = await _headers(db)
    response = await _upload(client, headers, data)
    assert response.status_code == expected, response.text
    assert r2["put"] == {}
    assert (await db.scalar(select(BannerImage.id))) is None


async def test_upload_too_large_is_413(client, db, r2):
    headers = await _headers(db)
    response = await _upload(client, headers, b"\0" * (banner_image_service.MAX_UPLOAD_BYTES + 1))
    assert response.status_code == 413


async def test_upload_without_storage_is_503(client, db, monkeypatch):
    monkeypatch.setattr(settings, "MEDIA_R2_BUCKET", None)
    headers = await _headers(db)
    assert (await _upload(client, headers, _image_bytes(1920, 600))).status_code == 503


async def test_upload_failure_in_r2_is_502_and_leaves_no_row(client, db, r2, monkeypatch):
    async def failing_put(*args, **kwargs):
        raise r2_storage.StorageError("caido")

    monkeypatch.setattr(r2_storage, "put_object", failing_put)
    headers = await _headers(db)
    assert (await _upload(client, headers, _image_bytes(1920, 600))).status_code == 502
    assert (await db.scalar(select(BannerImage.id))) is None


async def test_upload_requires_admin(client, r2):
    assert (await _upload(client, {}, _image_bytes(1920, 600))).status_code == 401


# --- CRUD admin ---------------------------------------------------------------------------


async def test_create_appends_position_and_is_audited(client, db, r2):
    headers = await _headers(db)
    first = await _create(client, headers, db, linkUrl="/categorias/herramientas")
    mobile = await _image(db, "HOME_HERO", "MOBILE")
    second = await _create(client, headers, db, mobileImageUuid=mobile.uuid)

    assert (first["position"], second["position"]) == (0, 1)
    assert first["status"] == "LIVE"
    assert first["linkUrl"] == "/categorias/herramientas"
    assert first["mobileImage"] is None
    assert second["mobileImage"]["uuid"] == mobile.uuid
    assert first["desktopImage"]["url"].startswith("https://media.example.com/banners/")

    audit = (await db.execute(select(AdminAuditLog.action).where(AdminAuditLog.resource_id == first["uuid"]))).scalars().all()
    assert audit == ["banner.create"]


async def test_requires_admin_token(client):
    assert (await client.get(BASE)).status_code == 401


@pytest.mark.parametrize("link, ok", [
    ("/ofertas?utm_source=home", True),
    ("https://wa.me/5215555555555", True),
    ("//evil.com", False),
    ("/\\evil.com", False),
    ("javascript:alert(1)", False),
    ("http://ejemplo.com", False),
    ("data:text/html,hola", False),
])
async def test_link_url_validation(client, db, r2, link, ok):
    headers = await _headers(db)
    image = await _image(db)
    response = await client.post(BASE, headers=headers, json={
        "placement": "HOME_HERO", "title": "x", "altText": "x", "linkUrl": link, "desktopImageUuid": image.uuid,
    })
    assert (response.status_code == 201) is ok, response.text


async def test_create_rejects_image_of_other_placement_or_variant(client, db, r2):
    headers = await _headers(db)
    promo = await _image(db, "HOME_PROMO", "DESKTOP")
    mobile = await _image(db, "HOME_HERO", "MOBILE")
    for image_uuid in (promo.uuid, mobile.uuid, "no-existe"):
        response = await client.post(BASE, headers=headers, json={
            "placement": "HOME_HERO", "title": "x", "altText": "x", "desktopImageUuid": image_uuid,
        })
        assert response.status_code == 422, response.text


async def test_window_validation(client, db, r2):
    headers = await _headers(db)
    now = datetime.now(timezone.utc)
    image = await _image(db)
    payload = {"placement": "HOME_HERO", "title": "x", "altText": "x", "desktopImageUuid": image.uuid}
    bad = await client.post(BASE, headers=headers, json={**payload, "startsAt": _iso(now), "endsAt": _iso(now - timedelta(hours=1))})
    assert bad.status_code == 422
    naive = await client.post(BASE, headers=headers, json={**payload, "startsAt": "2026-12-01T00:00:00"})
    assert naive.status_code == 422

    # Un PATCH parcial se valida contra la ventana ya guardada.
    banner = await _create(client, headers, db, startsAt=_iso(now + timedelta(days=1)))
    response = await client.patch(f"{BASE}/{banner['uuid']}", headers=headers, json={"endsAt": _iso(now)})
    assert response.status_code == 422


async def test_patch_is_partial_and_audited(client, db, r2):
    headers = await _headers(db)
    banner = await _create(client, headers, db, linkUrl="/ofertas")
    response = await client.patch(f"{BASE}/{banner['uuid']}", headers=headers, json={"isActive": False, "linkUrl": None})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["isActive"] is False and body["status"] == "INACTIVE"
    assert body["linkUrl"] is None
    assert body["title"] == banner["title"]

    null_title = await client.patch(f"{BASE}/{banner['uuid']}", headers=headers, json={"title": None})
    assert null_title.status_code == 422

    audit = (await db.execute(
        select(AdminAuditLog).where(AdminAuditLog.resource_id == banner["uuid"], AdminAuditLog.action == "banner.update")
    )).scalar_one()
    assert audit.detail["before"]["isActive"] is True and audit.detail["after"]["isActive"] is False


async def test_list_filters_by_status_and_placement(client, db, r2):
    headers = await _headers(db)
    now = datetime.now(timezone.utc)
    live = await _create(client, headers, db)
    scheduled = await _create(client, headers, db, startsAt=_iso(now + timedelta(days=1)))
    expired = await _create(client, headers, db, startsAt=_iso(now - timedelta(days=2)), endsAt=_iso(now - timedelta(days=1)))
    inactive = await _create(client, headers, db, isActive=False)
    promo = await _create(client, headers, db, placement="HOME_PROMO")

    all_hero = (await client.get(BASE, headers=headers, params={"placement": "HOME_HERO"})).json()
    assert all_hero["total"] == 4
    assert [d["uuid"] for d in all_hero["docs"]] == [live["uuid"], scheduled["uuid"], expired["uuid"], inactive["uuid"]]
    assert [d["status"] for d in all_hero["docs"]] == ["LIVE", "SCHEDULED", "EXPIRED", "INACTIVE"]

    for status, expected in (("LIVE", {live["uuid"], promo["uuid"]}), ("SCHEDULED", {scheduled["uuid"]}),
                             ("EXPIRED", {expired["uuid"]}), ("INACTIVE", {inactive["uuid"]})):
        body = (await client.get(BASE, headers=headers, params={"status": status})).json()
        assert {d["uuid"] for d in body["docs"]} == expected, status

    detail = await client.get(f"{BASE}/{promo['uuid']}", headers=headers)
    assert detail.status_code == 200 and detail.json()["placement"] == "HOME_PROMO"
    assert (await client.get(f"{BASE}/no-existe", headers=headers)).status_code == 404


async def test_reorder(client, db, r2):
    headers = await _headers(db)
    a, b, c = [await _create(client, headers, db, title=t) for t in ("a", "b", "c")]
    other = await _create(client, headers, db, placement="HOME_PROMO")

    response = await client.put(f"{BASE}/order", headers=headers, json={"placement": "HOME_HERO", "uuids": [c["uuid"], a["uuid"], b["uuid"]]})
    assert response.status_code == 200, response.text
    assert [(d["uuid"], d["position"]) for d in response.json()["docs"]] == [(c["uuid"], 0), (a["uuid"], 1), (b["uuid"], 2)]

    for uuids in ([c["uuid"], a["uuid"]], [c["uuid"], a["uuid"], b["uuid"], other["uuid"]], [a["uuid"], a["uuid"], b["uuid"]]):
        bad = await client.put(f"{BASE}/order", headers=headers, json={"placement": "HOME_HERO", "uuids": uuids})
        assert bad.status_code == 409, uuids

    audit = (await db.execute(select(AdminAuditLog.action).where(AdminAuditLog.action == "banner.reorder"))).scalars().all()
    assert audit == ["banner.reorder"]


async def test_delete_only_super_admin(client, db, r2):
    staff = await _headers(db, "staff")
    banner = await _create(client, staff, db)
    assert (await client.delete(f"{BASE}/{banner['uuid']}", headers=staff)).status_code == 403

    super_admin = await _headers(db, "super_admin")
    assert (await client.delete(f"{BASE}/{banner['uuid']}", headers=super_admin)).status_code == 204
    assert (await db.scalar(select(Banner.id).where(Banner.uuid == banner["uuid"]))) is None
    assert (await client.delete(f"{BASE}/{banner['uuid']}", headers=super_admin)).status_code == 404


# --- Lectura publica ----------------------------------------------------------------------


async def test_public_lists_only_live_in_order(client, db, r2):
    headers = await _headers(db)
    now = datetime.now(timezone.utc)
    first = await _create(client, headers, db, linkUrl="/ofertas")
    await _create(client, headers, db, startsAt=_iso(now + timedelta(hours=1)))
    await _create(client, headers, db, endsAt=_iso(now - timedelta(seconds=1)), startsAt=_iso(now - timedelta(days=1)))
    await _create(client, headers, db, isActive=False)
    second = await _create(client, headers, db, startsAt=_iso(now - timedelta(minutes=1)), endsAt=_iso(now + timedelta(days=1)))
    promo = await _create(client, headers, db, placement="HOME_PROMO")
    await client.put(f"{BASE}/order", headers=headers, json={"placement": "HOME_HERO", "uuids": [
        d["uuid"] for d in reversed((await client.get(BASE, headers=headers, params={"placement": "HOME_HERO"})).json()["docs"])
    ]})

    api_key = {"x-api-key": settings.X_API_KEY}
    assert (await client.get("/v1/banners")).status_code in (401, 403)

    hero = (await client.get("/v1/banners", headers=api_key, params={"placement": "HOME_HERO"})).json()["docs"]
    assert [d["uuid"] for d in hero] == [second["uuid"], first["uuid"]]
    assert set(hero[1]) == {"uuid", "placement", "altText", "linkUrl", "desktopImage", "mobileImage"}
    assert set(hero[1]["desktopImage"]) == {"url", "width", "height"}
    assert hero[1]["linkUrl"] == "/ofertas"

    everything = (await client.get("/v1/banners", headers=api_key)).json()["docs"]
    assert [d["placement"] for d in everything] == ["HOME_HERO", "HOME_HERO", "HOME_PROMO"]
    assert everything[-1]["uuid"] == promo["uuid"]

    assert (await client.get("/v1/banners", headers=api_key, params={"placement": "OTRO"})).status_code == 422


# --- Limpieza de huerfanas ----------------------------------------------------------------


async def test_prune_orphan_images(client, db, r2):
    headers = await _headers(db)
    banner = await _create(client, headers, db)
    used_uuid = banner["desktopImage"]["uuid"]
    orphan = await _image(db)

    # Recien subida: dentro de la gracia de 24 h, no se toca.
    assert await banner_image_service.prune_orphan_images(db) == 0

    later = datetime.now(timezone.utc) + timedelta(hours=25)
    assert await banner_image_service.prune_orphan_images(db, now=later) == 1
    assert r2["deleted"] == [orphan.storage_key]
    remaining = (await db.execute(select(BannerImage.uuid))).scalars().all()
    assert remaining == [used_uuid]


async def test_prune_is_noop_without_storage(db, monkeypatch):
    monkeypatch.setattr(settings, "MEDIA_R2_BUCKET", None)
    await _image(db)
    assert await banner_image_service.prune_orphan_images(db, now=datetime.now(timezone.utc) + timedelta(days=2)) == 0
