"""Banners de la tienda: lectura publica (GET /v1/banners) y CRUD de /v1/admin/banners.

Postgres es la fuente de verdad; el storefront cachea la respuesta publica unos segundos
(revalidate en Next.js), asi que un cambio aparece sin redeploy. Las imagenes se suben antes
por separado (banner_image_service) y aqui solo se referencian por uuid."""
import uuid as uuid_lib
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import and_, bindparam, func, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_user import AdminUser
from app.models.banner import Banner, BannerImage

_ORDER = (Banner.placement, Banner.position, Banner.id)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def live_condition(now: datetime):
    """Activo y dentro de su ventana: starts_at incluido, ends_at excluido."""
    return and_(
        Banner.is_active.is_(True),
        or_(Banner.starts_at.is_(None), Banner.starts_at <= now),
        or_(Banner.ends_at.is_(None), Banner.ends_at > now),
    )


def _status_condition(status: str, now: datetime):
    if status == "LIVE":
        return live_condition(now)
    if status == "SCHEDULED":
        return and_(Banner.is_active.is_(True), Banner.starts_at > now)
    if status == "EXPIRED":
        return and_(Banner.is_active.is_(True), Banner.ends_at <= now)
    return not_(Banner.is_active)  # INACTIVE


async def list_live_banners(db: AsyncSession, placement: str | None) -> list[Banner]:
    stmt = select(Banner).where(live_condition(_now()))
    if placement:
        stmt = stmt.where(Banner.placement == placement)
    return list((await db.execute(stmt.order_by(*_ORDER))).scalars().all())


async def list_banners(
    db: AsyncSession, placement: str | None, status: str | None, limit: int, offset: int,
) -> tuple[int, list[Banner]]:
    stmt = select(Banner)
    if placement:
        stmt = stmt.where(Banner.placement == placement)
    if status:
        stmt = stmt.where(_status_condition(status, _now()))
    total = await db.scalar(select(func.count()).select_from(stmt.with_only_columns(Banner.id).subquery()))
    rows = (await db.execute(stmt.order_by(*_ORDER).limit(limit).offset(offset))).scalars().all()
    return total, list(rows)


async def get_banner(db: AsyncSession, banner_uuid: str) -> Banner:
    row = await db.scalar(select(Banner).where(Banner.uuid == banner_uuid))
    if row is None:
        raise HTTPException(status_code=404, detail="Banner no encontrado.")
    return row


async def _resolve_image(db: AsyncSession, image_uuid: str, placement: str, variant: str) -> BannerImage:
    """FOR KEY SHARE: mientras esta transaccion no termine, la limpieza de huerfanas no puede
    borrar la imagen (y si ya la borro, aqui simplemente no aparece -> 422)."""
    image = await db.scalar(
        select(BannerImage).where(BannerImage.uuid == image_uuid).with_for_update(key_share=True)
    )
    if image is None:
        raise HTTPException(status_code=422, detail=f"La imagen {image_uuid} no existe; subela de nuevo.")
    if image.placement != placement or image.variant != variant:
        raise HTTPException(
            status_code=422,
            detail=f"La imagen {image_uuid} se subio para {image.placement}/{image.variant}, no para {placement}/{variant}.",
        )
    return image


def _check_window(starts_at: datetime | None, ends_at: datetime | None) -> None:
    if starts_at is not None and ends_at is not None and ends_at <= starts_at:
        raise HTTPException(status_code=422, detail="endsAt debe ser posterior a startsAt.")


def snapshot(row: Banner) -> dict[str, Any]:
    """Estado legible para la bitacora de auditoria."""
    return {
        "placement": row.placement,
        "title": row.title,
        "altText": row.alt_text,
        "linkUrl": row.link_url,
        "desktopImageUuid": row.desktop_image.uuid if row.desktop_image else None,
        "mobileImageUuid": row.mobile_image.uuid if row.mobile_image else None,
        "position": row.position,
        "isActive": row.is_active,
        "startsAt": row.starts_at.isoformat() if row.starts_at else None,
        "endsAt": row.ends_at.isoformat() if row.ends_at else None,
    }


async def _reload(db: AsyncSession, row: Banner) -> Banner:
    await db.flush()
    await db.refresh(row, attribute_names=["desktop_image", "mobile_image", "created_at", "updated_at"])
    return row


async def create_banner(db: AsyncSession, admin: AdminUser, data: dict[str, Any]) -> Banner:
    """`data` = BannerCreate.model_dump(). Queda al final de su placement."""
    placement = data["placement"]
    _check_window(data.get("starts_at"), data.get("ends_at"))
    desktop = await _resolve_image(db, data["desktop_image_uuid"], placement, "DESKTOP")
    mobile = (
        await _resolve_image(db, data["mobile_image_uuid"], placement, "MOBILE")
        if data.get("mobile_image_uuid") else None
    )
    last = await db.scalar(select(func.max(Banner.position)).where(Banner.placement == placement))
    row = Banner(
        uuid=str(uuid_lib.uuid4()), placement=placement, title=data["title"], alt_text=data["alt_text"],
        link_url=data.get("link_url"), desktop_image=desktop, mobile_image=mobile,
        position=(last + 1) if last is not None else 0, is_active=data.get("is_active", True),
        starts_at=data.get("starts_at"), ends_at=data.get("ends_at"), updated_by_admin_id=admin.id,
    )
    db.add(row)
    return await _reload(db, row)


_NOT_NULLABLE = ("title", "alt_text", "desktop_image_uuid", "is_active")


async def update_banner(
    db: AsyncSession, admin: AdminUser, banner_uuid: str, fields: dict[str, Any],
) -> tuple[Banner, dict[str, Any]]:
    """`fields` viene de model_dump(exclude_unset=True). Devuelve (fila, estado anterior)."""
    row = await get_banner(db, banner_uuid)
    before = snapshot(row)
    for name in _NOT_NULLABLE:
        if name in fields and fields[name] is None:
            raise HTTPException(status_code=422, detail=f"{name} no puede ser null.")

    starts_at = fields["starts_at"] if "starts_at" in fields else row.starts_at
    ends_at = fields["ends_at"] if "ends_at" in fields else row.ends_at
    _check_window(starts_at, ends_at)

    if "desktop_image_uuid" in fields:
        row.desktop_image = await _resolve_image(db, fields["desktop_image_uuid"], row.placement, "DESKTOP")
    if "mobile_image_uuid" in fields:
        row.mobile_image = (
            await _resolve_image(db, fields["mobile_image_uuid"], row.placement, "MOBILE")
            if fields["mobile_image_uuid"] else None
        )
    for name in ("title", "alt_text", "link_url", "is_active"):
        if name in fields:
            setattr(row, name, fields[name])
    row.starts_at, row.ends_at = starts_at, ends_at
    row.updated_by_admin_id = admin.id
    row.updated_at = func.now()
    await _reload(db, row)
    return row, before


async def reorder_banners(db: AsyncSession, admin: AdminUser, placement: str, uuids: list[str]) -> list[Banner]:
    """`uuids` debe ser exactamente el conjunto de banners del placement (todos los estados),
    sin repetidos - si no, 409 (el admin recarga la lista: alguien mas creo o borro uno)."""
    rows = (await db.execute(
        select(Banner).where(Banner.placement == placement).with_for_update(of=Banner)
    )).unique().scalars().all()
    by_uuid = {r.uuid: r for r in rows}
    if len(uuids) != len(set(uuids)) or set(uuids) != set(by_uuid):
        raise HTTPException(
            status_code=409,
            detail="La lista debe incluir exactamente todos los banners de ese placement, sin repetidos. Recarga la lista.",
        )
    params = [
        {"b_id": by_uuid[u].id, "b_position": i}
        for i, u in enumerate(uuids) if by_uuid[u].position != i
    ]
    if params:
        await db.execute(
            update(Banner).where(Banner.id == bindparam("b_id"))
            .values(position=bindparam("b_position"), updated_at=func.now(), updated_by_admin_id=admin.id)
            .execution_options(dml_strategy="core_only"),
            params,
        )
        for row in rows:
            await db.refresh(row)
    return sorted(rows, key=lambda r: (r.position, r.id))


async def delete_banner(db: AsyncSession, banner_uuid: str) -> dict[str, Any]:
    """Borrado real. Sus imagenes quedan sin uso y las borra la limpieza diaria. Devuelve lo
    borrado, para la bitacora."""
    row = await get_banner(db, banner_uuid)
    data = snapshot(row)
    await db.delete(row)
    await db.flush()
    return data
